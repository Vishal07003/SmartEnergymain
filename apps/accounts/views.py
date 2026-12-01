from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.core.cache import cache
from django.conf import settings
import secrets
import logging
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.throttling import ScopedRateThrottle
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError
from drf_spectacular.utils import extend_schema, OpenApiResponse

from apps.accounts.serializers import (
    CustomTokenObtainPairSerializer,
    CurrentUserProfileSerializer,
    ChangePasswordSerializer,
    LogoutSerializer,
    RegisterSerializer,
    ForgotPasswordRequestSerializer,
    PasswordResetConfirmSerializer,
    EmailVerificationSerializer,
)

OTP_EXPIRY_SECONDS = 900  # 15 minutes
OTP_MAX_REQUESTS_PER_WINDOW = 3
OTP_MAX_VERIFY_ATTEMPTS = 5


def _atomic_increment_counter(key: str, timeout: int) -> int:
    """
    Atomically initializes (if absent) and increments a cache counter.
    Safe across multiple workers with RedisCache and in-process with LocMemCache.
    """
    cache.add(key, 0, timeout=timeout)
    try:
        return cache.incr(key)
    except ValueError:
        cache.add(key, 0, timeout=timeout)
        try:
            return cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=timeout)
            return 1


class RegisterView(APIView):
    """
    User self-registration. Creates an inactive account and dispatches an email OTP.
    Never exposes verification tokens or JWTs prior to email verification.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_register'
    serializer_class = RegisterSerializer

    @extend_schema(
        summary="User Self-Registration",
        description="Creates a new unverified user account and sends an email verification OTP.",
        request=RegisterSerializer,
        responses={
            201: OpenApiResponse(description="User registered successfully; verification email dispatched"),
            400: OpenApiResponse(description="Validation error"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        # Generate cryptographically secure 6-digit email verification OTP
        email = user.email.strip().lower()
        otp = f"{secrets.randbelow(900000) + 100000}"
        cache.set(f"email_verify_otp_{email}", otp, timeout=OTP_EXPIRY_SECONDS)

        try:
            send_mail(
                subject="Smart Energy Manager - Verify Your Email",
                message=(
                    f"Hello {user.first_name or user.username},\n\n"
                    f"Your 6-digit email verification code is:\n\n"
                    f"    {otp}\n\n"
                    f"This code will expire in 15 minutes.\n"
                ),
                from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None),
                recipient_list=[email],
                fail_silently=False,
            )
        except Exception as e:
            logger.error(f"Failed to send verification email to {email}: {e}")

        return Response({
            "detail": "Account registered successfully. Please verify your email using the code sent to your address.",
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
            },
        }, status=status.HTTP_201_CREATED)


class VerifyEmailView(APIView):
    """
    Verify user email with single-use OTP or token.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_verify_email'
    serializer_class = EmailVerificationSerializer

    @extend_schema(
        summary="Verify Email Address",
        description="Confirms user email address with verification OTP/token and activates the account.",
        request=EmailVerificationSerializer,
        responses={
            200: OpenApiResponse(description="Email verified successfully"),
            400: OpenApiResponse(description="Invalid or expired token"),
            429: OpenApiResponse(description="Too many failed verification attempts"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data['email'].strip().lower()
        token = serializer.validated_data['token'].strip()

        attempts_key = f"email_verify_attempts_{email}"
        attempts = cache.get(attempts_key, 0)
        if attempts >= OTP_MAX_VERIFY_ATTEMPTS:
            cache.delete(f"email_verify_otp_{email}")
            return Response(
                {"detail": "Too many failed verification attempts. Please request a new verification code."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        user = User.objects.filter(email__iexact=email).first()
        otp_key = f"email_verify_otp_{email}"
        cached_otp = cache.get(otp_key)

        is_valid = False
        if user and cached_otp and secrets.compare_digest(str(cached_otp).strip(), token):
            is_valid = True
            cache.delete(otp_key)
        elif user and default_token_generator.check_token(user, token):
            is_valid = True

        if not is_valid:
            new_attempts = _atomic_increment_counter(attempts_key, OTP_EXPIRY_SECONDS)
            if new_attempts >= OTP_MAX_VERIFY_ATTEMPTS:
                cache.delete(otp_key)
            return Response({"detail": "Invalid or expired verification token."}, status=status.HTTP_400_BAD_REQUEST)

        cache.delete(attempts_key)
        user.is_active = True
        user.save(update_fields=['is_active'])

        return Response({"detail": "Email verified successfully. You can now log in."}, status=status.HTTP_200_OK)


logger = logging.getLogger(__name__)

class ForgotPasswordView(APIView):
    """
    Dispatches a cryptographically secure 6-digit password reset OTP to registered email,
    with per-email and per-IP rate limiting and non-enumerating responses.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_forgot_password'
    serializer_class = ForgotPasswordRequestSerializer

    @extend_schema(
        summary="Forgot Password",
        description="Generates a secure 6-digit OTP code, enforces rate limiting, and sends recovery email.",
        request=ForgotPasswordRequestSerializer,
        responses={
            200: OpenApiResponse(description="Password reset OTP dispatched"),
            429: OpenApiResponse(description="Rate limit exceeded"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data['email'].strip().lower()

        # Atomic per-email rate limit regardless of whether the email is registered
        rate_key = f"pwd_reset_req_count_{email}"
        if cache.get(rate_key, 0) >= OTP_MAX_REQUESTS_PER_WINDOW:
            return Response(
                {"detail": "Too many password reset requests. Please try again later."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        new_req_count = _atomic_increment_counter(rate_key, OTP_EXPIRY_SECONDS)
        if new_req_count > OTP_MAX_REQUESTS_PER_WINDOW:
            return Response(
                {"detail": "Too many password reset requests. Please try again later."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            # Cryptographically secure 6-digit OTP
            otp = f"{secrets.randbelow(900000) + 100000}"
            cache.set(f"password_reset_otp_{email}", otp, timeout=OTP_EXPIRY_SECONDS)
            cache.delete(f"pwd_reset_attempts_{email}")

            subject = "Smart Energy Manager - Password Reset Verification Code"
            message = (
                f"Hello {user.first_name or user.username},\n\n"
                f"Your 6-digit password reset verification code is:\n\n"
                f"    {otp}\n\n"
                f"This code will expire in 15 minutes.\n"
                f"If you did not request a password reset, please ignore this email.\n\n"
                f"Smart Energy Manager Security Team"
            )
            try:
                send_mail(
                    subject=subject,
                    message=message,
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None),
                    recipient_list=[email],
                    fail_silently=False,
                )
            except Exception as e:
                logger.error(f"Failed to send password reset OTP email to {email}: {e}")

        return Response({
            "detail": "If an account exists with this email, password recovery instructions have been sent.",
        }, status=status.HTTP_200_OK)


class ResetPasswordConfirmView(APIView):
    """
    Sets new password using verified 6-digit OTP code with brute-force attempt limits.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_reset_password'
    serializer_class = PasswordResetConfirmSerializer

    @extend_schema(
        summary="Reset Password with OTP Code",
        description="Updates password following OTP verification with attempt limiting.",
        request=PasswordResetConfirmSerializer,
        responses={
            200: OpenApiResponse(description="Password reset successfully"),
            400: OpenApiResponse(description="Invalid OTP or validation error"),
            429: OpenApiResponse(description="Too many failed verification attempts"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data['email'].strip().lower()
        token = serializer.validated_data['token'].strip()
        new_password = serializer.validated_data['new_password']

        cache_key = f"password_reset_otp_{email}"
        attempts_key = f"pwd_reset_attempts_{email}"
        attempts = cache.get(attempts_key, 0)

        if attempts >= OTP_MAX_VERIFY_ATTEMPTS:
            cache.delete(cache_key)
            return Response(
                {"detail": "Too many failed verification attempts. Please request a new verification code."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        user = User.objects.filter(email__iexact=email, is_active=True).first()
        cached_otp = cache.get(cache_key)

        is_valid = False
        if user and cached_otp and secrets.compare_digest(str(cached_otp).strip(), token):
            is_valid = True
            cache.delete(cache_key)
        elif user and default_token_generator.check_token(user, token):
            is_valid = True

        if not is_valid:
            new_attempts = _atomic_increment_counter(attempts_key, OTP_EXPIRY_SECONDS)
            if new_attempts >= OTP_MAX_VERIFY_ATTEMPTS:
                cache.delete(cache_key)
            return Response(
                {"detail": "Invalid or expired verification code. Please request a new code."},
                status=status.HTTP_400_BAD_REQUEST
            )

        cache.delete(attempts_key)
        user.set_password(new_password)
        user.save()

        return Response({
            "detail": "Password has been reset successfully. You can now log in."
        }, status=status.HTTP_200_OK)


class CustomTokenObtainPairView(TokenObtainPairView):
    """
    Authenticate user using username/password and return JWT tokens plus user profile.
    """
    serializer_class = CustomTokenObtainPairSerializer

    @extend_schema(
        summary="User Login",
        description="Authenticates registered user, returning JWT access & refresh tokens along with profile details.",
        responses={
            200: CustomTokenObtainPairSerializer,
            401: OpenApiResponse(description="Invalid credentials"),
        }
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class LogoutView(APIView):
    """
    Invalidate and blacklist the provided refresh token.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = LogoutSerializer

    @extend_schema(
        summary="User Logout",
        description="Blacklists the provided JWT refresh token, preventing further token renewals.",
        request=LogoutSerializer,
        responses={
            200: OpenApiResponse(description="Successfully logged out"),
            400: OpenApiResponse(description="Invalid or expired token"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            refresh_token = serializer.validated_data['refresh']
            token = RefreshToken(refresh_token)
            token.blacklist()
            return Response(
                {"detail": "Successfully logged out and session revoked."},
                status=status.HTTP_200_OK
            )
        except TokenError:
            return Response(
                {"detail": "Token is invalid, malformed, or already blacklisted."},
                status=status.HTTP_400_BAD_REQUEST
            )


class CurrentUserProfileView(APIView):
    """
    Retrieve or update current authenticated user's private profile and preferences.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Get Current User Profile",
        description="Returns detailed profile, department, block, and preference settings for the authenticated user.",
        responses={200: CurrentUserProfileSerializer}
    )
    def get(self, request):
        serializer = CurrentUserProfileSerializer(request.user)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Update Current User Profile",
        description="Allows the authenticated user to update email, name, phone, or notification preferences.",
        request=CurrentUserProfileSerializer,
        responses={200: CurrentUserProfileSerializer}
    )
    def patch(self, request):
        serializer = CurrentUserProfileSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class ChangePasswordView(APIView):
    """
    Change password for the authenticated user with old password verification.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = ChangePasswordSerializer

    @extend_schema(
        summary="Change Password",
        description="Securely changes the user's password following Django's password validation rules.",
        request=ChangePasswordSerializer,
        responses={
            200: OpenApiResponse(description="Password changed successfully"),
            400: OpenApiResponse(description="Validation error or incorrect old password"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {"detail": "Password has been updated successfully."},
            status=status.HTTP_200_OK
        )
