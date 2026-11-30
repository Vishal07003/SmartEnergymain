import logging
import os
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)

class FirebaseNotificationService:
    """
    Dispatches Firebase Cloud Messaging (FCM) push notifications
    for AI Anomaly events, critical thresholds, and facility alarms.
    """
    _initialized = False

    @classmethod
    def _init_firebase(cls):
        if cls._initialized:
            return True
        try:
            import firebase_admin
            from firebase_admin import credentials

            # Look for service account file if provided
            service_account_path = os.getenv('FIREBASE_CREDENTIALS_PATH', 'firebase-service-account.json')
            if os.path.exists(service_account_path):
                cred = credentials.Certificate(service_account_path)
                firebase_admin.initialize_app(cred)
            else:
                # Default app initialization
                firebase_admin.initialize_app()
            cls._initialized = True
            return True
        except Exception as e:
            logger.debug(f"[FCM] Firebase admin initialization skipped or unavailable: {e}")
            return False

    @classmethod
    def send_alert_push_notification(cls, alert, fcm_token: Optional[str] = None) -> bool:
        """
        Sends an AI Alert notification to device or topic.
        """
        if not cls._init_firebase():
            return False

        try:
            from firebase_admin import messaging

            title = f"AI Alert: {alert.title}"
            body = alert.description[:150]

            message_data = {
                "alertId": str(alert.id),
                "severity": str(alert.severity),
                "category": str(alert.category),
                "roomId": str(alert.room_id) if alert.room else "",
            }

            notification = messaging.Notification(
                title=title,
                body=body,
            )

            android_config = messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    channel_id="energy_alerts",
                    priority="max",
                    default_sound=True,
                    default_vibrate_timings=True,
                )
            )

            if fcm_token:
                msg = messaging.Message(
                    token=fcm_token,
                    notification=notification,
                    data=message_data,
                    android=android_config,
                )
            else:
                # Broadcast to campus facility topic
                msg = messaging.Message(
                    topic="campus_energy_alerts",
                    notification=notification,
                    data=message_data,
                    android=android_config,
                )

            response = messaging.send(msg)
            logger.info(f"[FCM] Successfully sent alert notification: {response}")
            return True
        except Exception as e:
            logger.error(f"[FCM] Failed to dispatch push notification: {e}")
            return False

