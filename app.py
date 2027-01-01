"""SpaManager Flask application factory and server entry point."""

from __future__ import annotations

import logging
import os
import uuid

from flask import Flask, Response, abort, render_template, request, send_from_directory
from waitress import serve

from config import (
    APP_ROOT,
    load_release_metadata,
    load_service_prices,
    load_settings,
)
from spa_manager_views import (
    SpaManagerApplication,
    SpaManagerViews,
)
from spa_manager_security import (
    MANAGER,
    PASSWORD_MIN_LENGTH,
    SecretManager,
    SessionStore,
    login_required,
    protect_route,
)
from spa_manager_storage import NOTE_MAX_LENGTH, SqliteRepository, has_unmigrated_json

STATIC_DIRECTORY = APP_ROOT / "static"
LOGGER = logging.getLogger(__name__)
# Far above the largest form. Without a limit, waitress accepts 1 GiB from anyone.
MAX_REQUEST_BYTES = 64 * 1024
HSTS_SECONDS = 365 * 24 * 60 * 60


def create_app(application: SpaManagerApplication | None = None) -> Flask:
    """Create and configure the Flask application.

    Args:
        application: Optional prebuilt dependency container for tests or
            embedding. When omitted, configuration and storage dependencies are
            created from the repository settings.

    Returns:
        A configured Flask application.
    """
    application = application or _build_application()
    app = Flask(
        __name__,
        static_folder=None,
        template_folder=str(APP_ROOT / "templates"),
    )
    app.config["SPA_MANAGER_APPLICATION"] = application
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
    app.extensions["spa_manager"] = application
    app.jinja_env.globals["NOTE_MAX_LENGTH"] = NOTE_MAX_LENGTH
    app.jinja_env.globals["PASSWORD_MIN_LENGTH"] = PASSWORD_MIN_LENGTH

    @app.before_request
    def reject_other_sites() -> None:
        """Refuse changes and logouts that a browser says another site started.

        This covers login and setup, which have no session for a CSRF token.
        Clients that do not send Sec-Fetch-Site still need the CSRF token.
        """
        if request.method in ("GET", "HEAD", "OPTIONS") and request.path != "/logout":
            return
        if request.headers.get("Sec-Fetch-Site", "") in ("cross-site", "same-site"):
            abort(403)

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        """Apply common security headers to every Flask response."""
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' https://fonts.bunny.net; "
            "font-src 'self' https://fonts.bunny.net; script-src 'self'; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'",
        )
        # Pages hold customer data: make browsers recheck the session every time.
        response.headers.setdefault("Cache-Control", "private, no-cache")
        if request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security",
                f"max-age={HSTS_SECONDS}",
            )
        return response

    @app.errorhandler(400)
    def bad_request(_error: object) -> tuple[str, int]:
        """Render the user-facing bad-request page."""
        return render_template("errors/400.html"), 400

    @app.errorhandler(403)
    def forbidden(_error: object) -> tuple[str, int]:
        """Render the user-facing forbidden page."""
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def page_not_found(_error: object) -> tuple[str, int]:
        """Render the user-facing not-found page."""
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def internal_server_error(error: object) -> tuple[str, int]:
        """Render a generic server-error page and log its correlation ID."""
        correlation_id = uuid.uuid4().hex[:8]
        LOGGER.error(
            "Internal Server Error: correlation_id=%s error=%s",
            correlation_id,
            error,
        )
        return render_template(
            "errors/500.html",
            correlation_id=correlation_id,
        ), 500

    @app.get("/static/<path:filename>")
    def static_file(filename: str) -> Response:
        """Serve static assets through Flask's secure file helper."""
        return send_from_directory(STATIC_DIRECTORY, filename)

    @app.route("/login", methods=("GET", "POST"))
    def login() -> Response:
        """Render or process login."""
        views = SpaManagerViews(application)
        if request.method == "GET":
            views._serve_login("/login")
        else:
            views._login(_form_values())
        return _response(views)

    @app.route("/setup", methods=("GET", "POST"))
    def setup() -> Response:
        """Render or process first-administrator setup."""
        views = SpaManagerViews(application)
        if request.method == "GET":
            views._serve_login("/setup")
        else:
            views._setup(_form_values())
        return _response(views)

    @app.get("/logout")
    def logout() -> Response:
        """End the current browser session."""
        views = SpaManagerViews(application)
        views._logout()
        return _response(views)

    @app.get("/")
    @app.get("/dashboard")
    @app.get("/health")
    @login_required()
    def application_page() -> Response:
        """Render an authenticated application-level page."""
        views = SpaManagerViews(application)
        if request.path == "/health":
            views._send_json({"status": "ok"})
        else:
            views._serve_dashboard(views._authenticated_username() or "")
        return _response(views)

    @app.get("/settings")
    @protect_route(MANAGER)
    def settings_page() -> Response:
        """Render the administrator settings page."""
        views = SpaManagerViews(application)
        views._serve_settings()
        return _response(views)

    @app.post("/settings/backups")
    @protect_route(MANAGER)
    def backup_setting_save() -> Response:
        """Turn the daily backup job on or off."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._save_backup_setting(_form_values())
        return _response(views)

    @app.get("/users")
    @protect_route(MANAGER)
    def user_list() -> Response:
        """Render the user list."""
        views = SpaManagerViews(application)
        views._serve_user_list()
        return _response(views)

    @app.get("/users/new")
    @protect_route(MANAGER)
    def user_new() -> Response:
        """Render the new-user form."""
        views = SpaManagerViews(application)
        views._serve_user_form(None)
        return _response(views)

    @app.get("/users/<record_id>/edit")
    @protect_route(MANAGER)
    def user_edit(record_id: str) -> Response:
        """Render the user edit form."""
        views = SpaManagerViews(application)
        views._serve_user_form(record_id)
        return _response(views)

    @app.post("/users")
    @app.post("/users/save")
    @protect_route(MANAGER)
    def user_save() -> Response:
        """Create or update a user."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._save_user(_form_values())
        return _response(views)

    @app.post("/users/<record_id>/delete")
    @protect_route(MANAGER)
    def user_delete(record_id: str) -> Response:
        """Delete a user after confirmation."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._delete_user(record_id, _form_values())
        return _response(views)

    @app.get("/customers")
    @login_required()
    def customer_list() -> Response:
        """Render the customer list."""
        views = SpaManagerViews(application)
        views._serve_customer_list()
        return _response(views)

    @app.get("/customers/new")
    @protect_route(MANAGER)
    def customer_new() -> Response:
        """Render the new-customer form."""
        views = SpaManagerViews(application)
        views._serve_customer_form(None)
        return _response(views)

    @app.get("/customers/<record_id>")
    @login_required()
    def customer_detail(record_id: str) -> Response:
        """Render a customer detail page."""
        views = SpaManagerViews(application)
        views._serve_customer_detail(record_id)
        return _response(views)

    @app.get("/customers/<record_id>/edit")
    @protect_route(MANAGER)
    def customer_edit(record_id: str) -> Response:
        """Render the customer edit form."""
        views = SpaManagerViews(application)
        views._serve_customer_form(record_id)
        return _response(views)

    @app.post("/customers")
    @app.post("/customers/save")
    @protect_route(MANAGER)
    def customer_save() -> Response:
        """Create or update a customer."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._save_customer(_form_values())
        return _response(views)

    @app.post("/customers/<record_id>/delete")
    @protect_route(MANAGER)
    def customer_delete(record_id: str) -> Response:
        """Delete a customer after confirmation."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._delete_record(
                "customers",
                record_id,
                "/customers",
                _form_values(),
                "customer",
            )
        return _response(views)

    @app.get("/properties")
    @login_required()
    def property_list() -> Response:
        """Render the property list."""
        views = SpaManagerViews(application)
        views._serve_property_list(request.args.to_dict(flat=False))
        return _response(views)

    @app.get("/properties/new")
    @protect_route(MANAGER)
    def property_new() -> Response:
        """Render the new-property form."""
        views = SpaManagerViews(application)
        views._serve_property_form(None, request.args.to_dict(flat=False))
        return _response(views)

    @app.get("/properties/<record_id>")
    @login_required()
    def property_detail(record_id: str) -> Response:
        """Render a property detail page."""
        views = SpaManagerViews(application)
        views._serve_property_detail(record_id)
        return _response(views)

    @app.get("/properties/<record_id>/edit")
    @protect_route(MANAGER)
    def property_edit(record_id: str) -> Response:
        """Render the property edit form."""
        views = SpaManagerViews(application)
        views._serve_property_form(record_id, request.args.to_dict(flat=False))
        return _response(views)

    @app.post("/properties")
    @app.post("/properties/save")
    @protect_route(MANAGER)
    def property_save() -> Response:
        """Create or update a property."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._save_property(_form_values())
        return _response(views)

    @app.post("/properties/<record_id>/delete")
    @protect_route(MANAGER)
    def property_delete(record_id: str) -> Response:
        """Delete a property after confirmation."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._delete_record(
                "properties",
                record_id,
                "/properties",
                _form_values(),
                "property",
            )
        return _response(views)

    @app.get("/hot-tubs")
    @login_required()
    def hot_tub_list() -> Response:
        """Render the hot-tub list."""
        views = SpaManagerViews(application)
        views._serve_hot_tub_list(request.args.to_dict(flat=False))
        return _response(views)

    @app.get("/hot-tubs/new")
    @protect_route(MANAGER)
    def hot_tub_new() -> Response:
        """Render the new-hot-tub form."""
        views = SpaManagerViews(application)
        views._serve_hot_tub_form(None, request.args.to_dict(flat=False))
        return _response(views)

    @app.get("/hot-tubs/<record_id>")
    @login_required()
    def hot_tub_detail(record_id: str) -> Response:
        """Render a hot-tub detail page."""
        views = SpaManagerViews(application)
        views._serve_hot_tub_detail(record_id)
        return _response(views)

    @app.get("/hot-tubs/<record_id>/edit")
    @protect_route(MANAGER)
    def hot_tub_edit(record_id: str) -> Response:
        """Render the hot-tub edit form."""
        views = SpaManagerViews(application)
        views._serve_hot_tub_form(record_id, request.args.to_dict(flat=False))
        return _response(views)

    @app.post("/hot-tubs")
    @app.post("/hot-tubs/save")
    @protect_route(MANAGER)
    def hot_tub_save() -> Response:
        """Create or update a hot tub."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._save_hot_tub(_form_values())
        return _response(views)

    @app.post("/hot-tubs/<record_id>/delete")
    @protect_route(MANAGER)
    def hot_tub_delete(record_id: str) -> Response:
        """Delete a hot tub after confirmation."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._delete_record(
                "hot_tubs",
                record_id,
                "/hot-tubs",
                _form_values(),
                "equipment",
            )
        return _response(views)

    @app.get("/visits")
    @login_required()
    def visit_list() -> Response:
        """Render the visit list."""
        views = SpaManagerViews(application)
        views._serve_visit_list(request.args.to_dict(flat=False))
        return _response(views)

    @app.get("/visits/new")
    @login_required()
    def visit_new() -> Response:
        """Render the new-visit form."""
        views = SpaManagerViews(application)
        views._serve_visit_form(None, request.args.to_dict(flat=False))
        return _response(views)

    @app.get("/visits/<record_id>")
    @login_required()
    def visit_detail(record_id: str) -> Response:
        """Render a visit detail page."""
        views = SpaManagerViews(application)
        views._serve_visit_detail(record_id)
        return _response(views)

    @app.get("/visits/<record_id>/edit")
    @login_required()
    def visit_edit(record_id: str) -> Response:
        """Render the visit edit form."""
        views = SpaManagerViews(application)
        views._serve_visit_form(record_id, request.args.to_dict(flat=False))
        return _response(views)

    @app.post("/visits")
    @app.post("/visits/save")
    @login_required()
    def visit_save() -> Response:
        """Create or update a visit."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._save_visit(_form_values())
        return _response(views)

    @app.post("/visits/<record_id>/delete")
    @protect_route(MANAGER)
    def visit_delete(record_id: str) -> Response:
        """Delete a visit after confirmation."""
        views = SpaManagerViews(application)
        if _require_csrf(views):
            views._delete_record(
                "visits",
                record_id,
                "/visits",
                _form_values(),
                "visit",
            )
        return _response(views)

    return app


def _build_application() -> SpaManagerApplication:
    """Build the dependency container from environment and config files."""
    settings = load_settings()
    settings.data_directory.mkdir(parents=True, exist_ok=True)
    if has_unmigrated_json(settings.data_directory):
        # Starting now would look like an empty install and reopen /setup.
        raise SystemExit(
            "JSON records found but no database. Run once, as the service user: "
            f"python spa_manager_migrate.py {settings.data_directory}"
        )
    secret_manager = SecretManager.create(
        settings.data_directory / ".secret-key",
        os.environ.get("SPA_MANAGER_DATA_KEY"),
    )
    repository = SqliteRepository(settings.data_directory, secret_manager)
    session_store = SessionStore(settings.session_lifetime_seconds)
    service_prices = load_service_prices(settings.sku_file)
    return SpaManagerApplication(
        settings=settings,
        repository=repository,
        session_store=session_store,
        service_prices=service_prices,
    )


def main() -> None:
    """Serve the application with waitress behind a local reverse proxy."""
    version, _last_push_date = load_release_metadata()
    flask_app = create_app()
    settings = flask_app.config["SPA_MANAGER_APPLICATION"].settings
    print(
        f"SpaManager {version} listening on http://{settings.host}:{settings.port}",
        flush=True,
    )
    # Sessions and login throttling live in memory, so run exactly one process.
    # Forwarded headers are trusted only from the reverse proxy on this host.
    serve(
        flask_app,
        host=settings.host,
        port=settings.port,
        trusted_proxy="127.0.0.1",
        trusted_proxy_count=1,
        trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
        clear_untrusted_proxy_headers=True,
        max_request_body_size=MAX_REQUEST_BYTES,
    )


def _form_values() -> dict[str, list[str]]:
    """Return submitted form values in the repository's expected shape."""
    return request.form.to_dict(flat=False)


def _require_csrf(views: SpaManagerViews) -> bool:
    """Require a valid CSRF token for an authenticated mutation."""
    if not views._valid_csrf(_form_values()):
        views._send_error_page("Invalid or expired form. Please try again.")
        return False
    return True


def _response(views: SpaManagerViews) -> Response:
    """Return the response produced by a view method."""
    if views.response is None:
        raise RuntimeError("View did not produce a response")
    return views.response


if __name__ == "__main__":
    main()
