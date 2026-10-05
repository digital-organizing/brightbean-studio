from django.apps import AppConfig


class AdsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.ads"
    verbose_name = "Ads"

    def ready(self):
        from django.db.models.signals import post_migrate

        post_migrate.connect(self._register_tasks, sender=self)

    @staticmethod
    def _register_tasks(sender, **kwargs):
        from apps.ads.tasks import ADS_SYNC_INTERVAL_SECONDS, run_ads_sync_cycle
        from apps.common.background import register_recurring_task

        register_recurring_task(
            run_ads_sync_cycle,
            repeat=ADS_SYNC_INTERVAL_SECONDS,
            verbose_name="run_ads_sync_cycle",
        )
