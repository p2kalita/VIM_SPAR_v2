"""
Outlook ingest outcome tracking: which emailed attachments became invoices.

Self-contained: the only hook into the app is init_outlook_tracking(app),
called from create_app() after register_routes(app) and before
db.create_all() so the new tables are created.
"""

from vim_logger import get_logger

logger = get_logger("vim.outlook_tracking")


def init_outlook_tracking(app) -> None:
    """Register models, the dashboard blueprint, and start the reconciler."""
    from vim.outlook_tracking import models  # noqa: F401  (registers tables)
    from vim.outlook_tracking.routes import bp
    from vim.outlook_tracking.reconciler import start_reconciler

    # admin_base.html shows the sidebar entry only when this is registered.
    app.jinja_env.globals["outlook_tracking_enabled"] = True
    if bp.name not in app.blueprints:
        app.register_blueprint(bp)
        logger.info("[OUTLOOK-TRACKING] Dashboard registered at /admin/outlook-outcomes")

    try:
        start_reconciler(app)
    except Exception:
        # Tracking must never stop the app from starting.
        logger.exception("[OUTLOOK-TRACKING] Could not start reconciler")
