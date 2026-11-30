"""
Alerts about Harbormaster, from its last status report (RestockRelay.harbormaster_view()): it stopped reporting, it
has been paused for long, or one account's client keeps being force-closed. Checked every minute by the scheduler;
sent through Armada's alert channels as restock notices (admins only), each kind at most once per cooldown.
"""
import logging

logger = logging.getLogger(__name__)

WATCH_SECONDS = 60  # how often the scheduler checks


def _span(seconds):
    minutes = int(seconds // 60)
    if minutes < 90:
        return f'{minutes} min'
    return f'{minutes // 60} h {minutes % 60:02d} min'


def harbormaster_problems(view, settings):
    """[(key, message, severity)] for what is wrong with Harbormaster now; [] when nothing is (or it never
    reported). key names the alert for its cooldown."""
    if view is None:
        return []
    problems = []
    if settings.hm_offline_enabled and view['ageSeconds'] >= settings.hm_offline_minutes * 60:
        how = 'disconnected' if not view['online'] else 'connected but silent'
        problems.append(('offline', f"Harbormaster has not reported for {_span(view['ageSeconds'])} ({how})",
                         'critical'))
    if not view['online']:
        return problems  # what it last said may be stale
    paused_for = view.get('pausedForSeconds')
    if (settings.hm_paused_enabled and view['paused'] and not view.get('maintenance') and paused_for is not None
            and paused_for >= settings.hm_paused_hours * 3600):
        problems.append(('paused', f'Harbormaster has been paused for {_span(paused_for)}: nothing automatic '
                                   'happens to any client', 'warning'))
    if settings.hm_force_close_enabled:
        window = settings.hm_force_close_hours * 3600
        for account in view['accounts']:
            count = sum(1 for age in account['forceCloseAges'] if age <= window)
            if count >= settings.hm_force_close_count:
                problems.append((f"force_close:{account['account']}",
                                 f"{account['account']}'s client was force-closed {count} times in the last "
                                 f'{settings.hm_force_close_hours:g} h', 'warning'))
    return problems


def watch_harbormaster(relay, alerts=None):
    """The scheduler's check (in an app context): sends an alert for each problem not in its cooldown."""
    from app.models.alert import AlertSettings
    from app.services.alert_service import AlertService
    settings = AlertSettings.get_settings()
    if not settings.alerts_enabled:
        return
    with relay.lock:
        view = relay.harbormaster_view()
    alerts = alerts or AlertService()
    for key, message, severity in harbormaster_problems(view, settings):
        alerts.send_harbormaster_alert(key, message, severity, settings.hm_cooldown_minutes)
