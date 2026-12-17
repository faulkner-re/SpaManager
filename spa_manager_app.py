#!/usr/bin/env python3
"""HTTP application for the SpaManager MVP."""

from __future__ import annotations

import configparser
import html
import math
import os
import re
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from blueprints import (
    CUSTOMER_BLUEPRINT,
    HOT_TUB_BLUEPRINT,
    VISIT_BLUEPRINT,
)
from spa_manager_security import (
    SessionStore,
    hash_password,
    verify_password,
)
from spa_manager_storage import (
    DataValidationError,
    JsonRepository,
)

APP_ROOT = Path(__file__).resolve().parent
TEMPLATES_DIRECTORY = APP_ROOT / "templates"
STATIC_DIRECTORY = APP_ROOT / "static"
NOTE_MAX_LENGTH = 512
REFERRAL_SOURCES = (
    "Cold Call",
    "Paper Ad",
    "Facebook",
    "Instagram",
    "Other",
)
BILLING_PREFERENCES = (
    "Cash",
    "Check",
    "ACH",
    "Other",
)
LEAD_STATUSES = (
    "Lead",
    "Active Customer",
    "Inactive Customer",
    "Do Not Contact",
)
PREFERRED_CONTACT_METHODS = (
    "Text",
    "Phone Call",
    "Email",
)
PRIMARY_SANITIZER_TYPES = (
    "Bromine",
    "Chlorine",
    "Saltwater System",
    "Biguanide",
)
SECONDARY_SANITIZER_TYPES = (
    "UV-C Light",
    "OZone",
    "Mineral System",
)
VISIT_FREQUENCIES = (
    "Weekly",
    "Bi-Weekly",
    "Monthly",
    "One Off",
)
US_STATES = (
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
)


class ApplicationSettings:
    """Application configuration loaded from config.ini and environment variables."""

    def __init__(
        self,
        host: str,
        port: int,
        data_directory: Path,
        session_lifetime_seconds: int,
        sku_file: Path,
    ) -> None:
        self.host = host
        self.port = port
        self.data_directory = data_directory
        self.session_lifetime_seconds = session_lifetime_seconds
        self.sku_file = sku_file


class SpaManagerApplication:
    """Hold application dependencies for HTTP handlers."""

    def __init__(
        self,
        settings: ApplicationSettings,
        repository: JsonRepository,
        session_store: SessionStore,
        service_prices: dict[str, str],
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.session_store = session_store
        self.service_prices = service_prices


def load_settings() -> ApplicationSettings:
    """Load server, data, session, and SKU settings.

    Returns:
        Validated application settings.

    Raises:
        ValueError: If configured values are invalid.
    """
    parser = configparser.ConfigParser()
    parser.read(APP_ROOT / "config.ini", encoding="utf-8")

    host = os.environ.get("SPA_MANAGER_HOST", parser.get("server", "host", fallback="0.0.0.0"))
    port_text = os.environ.get("SPA_MANAGER_PORT", parser.get("server", "port", fallback="8080"))
    data_directory_text = os.environ.get(
        "SPA_MANAGER_DATA_DIRECTORY",
        parser.get("storage", "data_directory", fallback="data"),
    )
    session_minutes_text = os.environ.get(
        "SPA_MANAGER_SESSION_MINUTES",
        parser.get("security", "session_minutes", fallback="480"),
    )

    try:
        port = int(port_text)
        session_minutes = int(session_minutes_text)
    except ValueError as error:
        raise ValueError("SPA_MANAGER_PORT and SPA_MANAGER_SESSION_MINUTES must be integers") from error
    if port < 1 or port > 65535:
        raise ValueError("Server port must be between 1 and 65535")
    if session_minutes < 1:
        raise ValueError("Session lifetime must be positive")

    data_directory = Path(data_directory_text)
    if not data_directory.is_absolute():
        data_directory = APP_ROOT / data_directory
    return ApplicationSettings(
        host=host,
        port=port,
        data_directory=data_directory,
        session_lifetime_seconds=session_minutes * 60,
        sku_file=APP_ROOT / "sku.ini",
    )


def load_service_prices(sku_file: Path) -> dict[str, str]:
    """Load service prices from a KEY=VALUE SKU file."""
    prices: dict[str, str] = {}
    with sku_file.open("r", encoding="utf-8") as sku_stream:
        for line in sku_stream:
            stripped_line = line.strip()
            if not stripped_line or stripped_line.startswith("#"):
                continue
            if "=" not in stripped_line:
                raise ValueError(f"Invalid SKU line: {stripped_line}")
            key, value = stripped_line.split("=", 1)
            prices[key.strip()] = value.strip()
    return prices


NOTICE_MESSAGES = {
    "saved": "Record saved.",
    "deleted": "Record deleted.",
}
NAV_ITEMS = (
    ("DASHBOARD", "/dashboard"),
    ("CUSTOMERS", "/customers"),
    ("PROPERTIES", "/properties"),
    ("HOT_TUBS", "/hot-tubs"),
    ("VISITS", "/visits"),
    ("SETTINGS", "/settings"),
)


class SpaManagerHandler(BaseHTTPRequestHandler):
    """Serve the JSON-backed SpaManager UI and mutations."""

    application: SpaManagerApplication
    server_version = "SpaManager/1.0"

    def do_GET(self) -> None:
        """Handle read-only HTTP routes."""
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)

        if path == "/static/styles.css":
            self._serve_stylesheet()
            return
        if path == "/static/app.js":
            self._serve_script()
            return
        if path in ("/login", "/setup"):
            self._serve_login(path)
            return
        if path == "/logout":
            self._logout()
            return

        username = self._authenticated_username()
        if username is None:
            self._redirect("/login")
            return

        if path in ("/", "/dashboard"):
            self._serve_dashboard(username)
        elif path == "/settings":
            self._serve_settings()
        elif CUSTOMER_BLUEPRINT.dispatch_get(self, path, query):
            return
        elif path == "/properties":
            self._serve_property_list(query)
        elif path == "/properties/new":
            self._serve_property_form(None, query)
        elif path.startswith("/properties/") and path.endswith("/edit"):
            record_id = path.split("/")[2]
            self._serve_property_form(record_id, query)
        elif path.startswith("/properties/"):
            record_id = path.split("/")[2]
            self._serve_property_detail(record_id)
        elif HOT_TUB_BLUEPRINT.dispatch_get(self, path, query):
            return
        elif VISIT_BLUEPRINT.dispatch_get(self, path, query):
            return
        elif path == "/health":
            self._send_json({"status": "ok"})
        else:
            self._send_html(HTTPStatus.NOT_FOUND, self._page("Not found", "<p>Page not found.</p>"))

    def do_POST(self) -> None:
        """Handle authenticated form submissions and login setup."""
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        form = self._parse_post_form()

        if path == "/login":
            self._login(form)
            return
        if path == "/setup":
            self._setup(form)
            return

        username = self._authenticated_username()
        if username is None:
            self._redirect("/login")
            return
        if not self._valid_csrf(form):
            self._send_error_page("Invalid or expired form. Please try again.")
            return

        if CUSTOMER_BLUEPRINT.dispatch_post(self, path, form):
            return
        elif path in ("/properties/save", "/properties"):
            self._save_property(form)
        elif path.startswith("/properties/") and path.endswith("/delete"):
            record_id = path.split("/")[2]
            self._delete_record("properties", record_id, "/properties", form, "property")
        elif HOT_TUB_BLUEPRINT.dispatch_post(self, path, form):
            return
        elif VISIT_BLUEPRINT.dispatch_post(self, path, form):
            return
        else:
            self._send_html(HTTPStatus.NOT_FOUND, self._page("Not found", "<p>Action not found.</p>"))

    def _serve_login(self, path: str) -> None:
        """Serve login or first-admin setup."""
        if path == "/setup" and self.application.repository.has_users():
            self._redirect("/login")
            return
        if path == "/login" and not self.application.repository.has_users():
            self._redirect("/setup")
            return
        if self._authenticated_username() is not None:
            self._redirect("/dashboard")
            return
        template_name = "setup.html" if path == "/setup" else "login.html"
        self._send_html(HTTPStatus.OK, self._load_template(template_name))

    def _setup(self, form: dict[str, list[str]]) -> None:
        """Create the first local administrator."""
        if self.application.repository.has_users():
            self._send_html(HTTPStatus.CONFLICT, self._page("Setup complete", "<p>Setup is already complete.</p>"))
            return
        username = _first(form, "username").strip()
        password = _first(form, "password")
        confirmation = _first(form, "confirmation")
        if len(username) < 3:
            self._send_error_page("Username must contain at least 3 characters.")
            return
        if len(password) < 8:
            self._send_error_page("Password must contain at least 8 characters.")
            return
        if password != confirmation:
            self._send_error_page("Passwords do not match.")
            return
        self.application.repository.create_record(
            "users",
            {
                "username": username,
                "password_hash": hash_password(password),
            },
        )
        self._login(form)

    def _login(self, form: dict[str, list[str]]) -> None:
        """Authenticate a user and create a browser session."""
        username = _first(form, "username").strip()
        password = _first(form, "password")
        user = self.application.repository.find_user(username)
        if user is None:
            self._send_error_page("Invalid username or password.")
            return
        encoded_hash = str(user.get("password_hash", ""))
        if not verify_password(password, encoded_hash):
            self._send_error_page("Invalid username or password.")
            return
        token, _ = self.application.session_store.create(username)
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header(
            "Set-Cookie",
            f"spa_manager_session={token}; HttpOnly; SameSite=Lax; Path=/",
        )
        self.send_header("Location", "/dashboard")
        self.end_headers()

    def _logout(self) -> None:
        """Delete the current browser session."""
        token = self._session_token()
        self.application.session_store.delete(token)
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header(
            "Set-Cookie",
            "spa_manager_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0",
        )
        self.send_header("Location", "/login")
        self.end_headers()

    def _serve_dashboard(self, username: str) -> None:
        """Serve the dashboard and upcoming visit summary."""
        today = _today_string()
        visits = self.application.repository.list_records("visits")
        today_visits = [
            visit
            for visit in visits
            if str(visit.get("date", "")) == today
            and str(visit.get("status", "")).lower() != "completed"
        ]
        upcoming_visits = [
            visit
            for visit in visits
            if str(visit.get("date", "")) > today
            and str(visit.get("status", "")).lower() != "completed"
        ]
        upcoming_visits.sort(key=lambda visit: (str(visit.get("date")), str(visit.get("time"))))

        price_rows = "".join(
            f"<li><strong>{html.escape(key)}</strong>: ${html.escape(value)}</li>"
            for key, value in sorted(self.application.service_prices.items())
        )
        body = (
            f"<h1>Welcome, {html.escape(username)}</h1>"
            "<section class=\"card-grid\">"
            f"{_summary_card('Customers', len(self.application.repository.list_records('customers')), '/customers')}"
            f"{_summary_card('Properties', len(self.application.repository.list_records('properties')), '/properties')}"
            f"{_summary_card('Hot tubs', len(self.application.repository.list_records('hot_tubs')), '/hot-tubs')}"
            f"{_summary_card('Visits', len(visits), '/visits')}"
            "</section>"
            "<section class=\"dashboard-columns\">"
            "<div><h2>Today's appointments</h2>"
            f"{_visit_summary(today_visits, 'No visits scheduled today.')}</div>"
            "<div><h2>Upcoming appointments</h2>"
            f"{_visit_summary(upcoming_visits[:10], 'No upcoming visits.')}</div>"
            "</section>"
            "<section><h2>Service prices</h2><ul>"
            f"{price_rows}</ul></section>"
        )
        self._send_html(HTTPStatus.OK, self._page("Dashboard", body))

    def _serve_settings(self) -> None:
        """Serve all values from config.ini and sku.ini."""
        parser = configparser.ConfigParser()
        parser.read(APP_ROOT / "config.ini", encoding="utf-8")

        config_sections = ""
        for section_name in parser.sections():
            config_rows = "".join(
                "<tr>"
                f"<td>{html.escape(key)}</td>"
                f"<td>{html.escape(str(value))}</td>"
                "</tr>"
                for key, value in parser.items(section_name)
            )
            config_sections += (
                f"<section><h2>{html.escape(section_name)}</h2>"
                "<div class=\"table-wrap\"><table>"
                f"<caption class=\"sr-only\">{html.escape(section_name)} settings</caption><thead><tr>"
                "<th scope=\"col\">Setting</th><th scope=\"col\">Value</th></tr></thead>"
                f"<tbody>{config_rows}</tbody></table></div></section>"
            )

        sku_rows = "".join(
            "<tr>"
            f"<td>{html.escape(key)}</td>"
            f"<td>{html.escape(str(value))}</td>"
            "</tr>"
            for key, value in sorted(self.application.service_prices.items())
        )
        body = (
            "<div class=\"list-heading\"><h1>Settings</h1></div>"
            "<section><h2>config.ini</h2>"
            f"{config_sections}</section>"
            "<section><h2>sku.ini</h2>"
            "<div class=\"table-wrap\"><table><caption class=\"sr-only\">SKU prices</caption><thead><tr>"
            "<th scope=\"col\">SKU</th><th scope=\"col\">Value</th></tr></thead>"
            f"<tbody>{sku_rows}</tbody></table></div></section>"
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Settings", self._blueprint_page("settings", body)),
        )

    def _serve_customer_list(self) -> None:
        """Serve the customer list."""
        customers = self.application.repository.list_records("customers")
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(_customer_display_name(customer))}</td>"
            f"<td>{html.escape(str(customer.get('phone', '')))}</td>"
            f"<td>{html.escape(str(customer.get('lead_status', customer.get('status', ''))))}</td>"
            f"<td><a class=\"button secondary\" href=\"/customers/{html.escape(str(customer['id']))}\" "
            f"aria-label=\"View customer: {html.escape(_customer_display_name(customer))}\">View</a>"
            f"<a class=\"button secondary\" href=\"/customers/{html.escape(str(customer['id']))}/edit\" "
            f"aria-label=\"Edit customer: {html.escape(_customer_display_name(customer))}\">Edit</a>"
            f"<a class=\"button secondary\" href=\"/properties?customer_id={html.escape(str(customer['id']))}\">Properties</a></td>"
            "</tr>"
            for customer in customers
        )
        body = (
            "<div class=\"list-heading\"><h1>Customers</h1>"
            "<a class=\"button\" href=\"/customers/new\">Add customer</a></div>"
            "<div class=\"table-wrap\"><table><caption class=\"sr-only\">Customers</caption><thead><tr><th scope=\"col\">Name</th><th scope=\"col\">Phone</th><th scope=\"col\">Status</th><th scope=\"col\">Actions</th></tr></thead>"
            f"<tbody>{rows or '<tr><td colspan=\"4\">No customers yet.</td></tr>'}</tbody></table></div>"
        )
        self._send_html(HTTPStatus.OK, self._page("Customers", body))

    def _serve_customer_detail(self, record_id: str) -> None:
        """Serve a read-only customer detail page."""
        record = self.application.repository.get_record("customers", record_id)
        if record is None:
            self._send_error_page("Customer not found.", HTTPStatus.NOT_FOUND)
            return
        properties = [
            prop
            for prop in self.application.repository.list_records("properties")
            if str(prop.get("customer_id")) == record_id
        ]
        property_links = "".join(
            f"<a class=\"button secondary\" href=\"/properties/{html.escape(str(prop['id']))}\">"
            f"{html.escape(_property_display_address(prop))}</a>"
            for prop in properties
        )
        fields = (
            ("Name", _customer_display_name(record)),
            ("Phone", str(record.get("phone", ""))),
            ("Email", str(record.get("email", ""))),
            ("Preferred Contact Method", str(record.get("preferred_contact_method", record.get("preferred_contact", "")))),
            ("Lead Status", str(record.get("lead_status", record.get("status", "")))),
            ("Referral Source", str(record.get("referral_source", ""))),
            ("Billing Preference", str(record.get("billing_preference", ""))),
            ("Start Date", str(record.get("start_date", ""))),
            ("Notes", str(record.get("notes", ""))),
        )
        related = (
            "<section class=\"detail-section\"><h2>Properties</h2>"
            f"{property_links or '<p>No properties yet.</p>'}</section>"
        )
        body = _detail_page(
            "Customer",
            record_id,
            fields,
            f"/customers/{record_id}/edit",
            "/customers",
            related,
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Customer", self._blueprint_page("customers", body)),
        )

    def _serve_customer_form(self, record_id: Optional[str]) -> None:
        """Serve create or edit customer form."""
        record = self.application.repository.get_record("customers", record_id) if record_id else {}
        if record_id and record is None:
            self._send_error_page("Customer not found.", HTTPStatus.NOT_FOUND)
            return
        record = record or {}
        referral_source = str(record.get("referral_source", ""))
        referral_options = "".join(
            "<option "
            f"value=\"{html.escape(option)}\""
            f"{' selected' if referral_source == option else ''}>"
            f"{html.escape(option)}</option>"
            for option in REFERRAL_SOURCES
        )
        lead_status = str(record.get("lead_status", record.get("status", "")))
        lead_status_options = "".join(
            "<option "
            f"value=\"{html.escape(option)}\""
            f"{' selected' if lead_status == option else ''}>"
            f"{html.escape(option)}</option>"
            for option in LEAD_STATUSES
        )
        billing_preference = str(record.get("billing_preference", ""))
        billing_options = "".join(
            "<option "
            f"value=\"{html.escape(option)}\""
            f"{' selected' if billing_preference == option else ''}>"
            f"{html.escape(option)}</option>"
            for option in BILLING_PREFERENCES
        )
        preferred_contact_method = str(
            record.get(
                "preferred_contact_method",
                record.get("preferred_contact", "Text"),
            )
            or "Text"
        )
        preferred_contact_options = "".join(
            "<option "
            f"value=\"{html.escape(option)}\""
            f"{' selected' if preferred_contact_method == option else ''}>"
            f"{html.escape(option)}</option>"
            for option in PREFERRED_CONTACT_METHODS
        )
        body = (
            "<div class=\"list-heading\"><h1>"
            f"{'Edit customer' if record_id else 'Add customer'}</h1></div>"
            "<form method=\"post\" action=\"/customers/save\" class=\"form-grid\">"
            f"{_csrf_field(self._session())}"
            f"<input type=\"hidden\" name=\"id\" value=\"{html.escape(str(record.get('id', '')))}\">"
            f"{_text_field('first_name', 'First Name', str(record.get('first_name', '')), True, 'given-name')}"
            f"{_text_field('last_name', 'Last Name', str(record.get('last_name', '')), True, 'family-name')}"
            f"{_phone_field('phone', 'Phone Number', str(record.get('phone', '')))}"
            f"{_email_field('email', 'Email', str(record.get('email', '')))}"
            f"<label>Preferred Contact Method<select name=\"preferred_contact_method\">"
            f"{preferred_contact_options}</select></label>"
            f"<label>Lead Status<select name=\"lead_status\">"
            "<option value=\"\">Select a status</option>"
            f"{lead_status_options}</select></label>"
            f"<label>Referral Source<select name=\"referral_source\">"
            "<option value=\"\">Select a source</option>"
            f"{referral_options}</select></label>"
            f"<label>Billing Preference<select name=\"billing_preference\">"
            "<option value=\"\">Select a preference</option>"
            f"{billing_options}</select></label>"
            f"{_date_field('start_date', 'Start Date', str(record.get('start_date', '')))}"
            f"{_text_area('notes', 'Notes', str(record.get('notes', '')))}"
            "<div class=\"form-actions\"><button type=\"submit\">Save customer</button>"
            "<a class=\"button secondary\" href=\"/customers\">Cancel</a>"
            f"{_delete_button('/customers', record_id)}</div></form>"
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Customer", self._blueprint_page("customers", body)),
        )

    def _save_customer(self, form: dict[str, list[str]]) -> None:
        """Create or update a customer record."""
        first_name = _first(form, "first_name").strip()
        last_name = _first(form, "last_name").strip()
        phone = _first(form, "phone").strip()
        email = _first(form, "email").strip()
        referral_source = _first(form, "referral_source").strip()
        lead_status = _first(form, "lead_status").strip()
        billing_preference = _first(form, "billing_preference").strip()
        preferred_contact_method = (
            _first(form, "preferred_contact_method").strip() or "Text"
        )
        start_date = _first(form, "start_date").strip()
        if not first_name or not last_name:
            self._send_error_page("First Name and Last Name are required.")
            return
        if phone and not _is_valid_phone(phone):
            self._send_error_page("Enter a valid phone number.")
            return
        if email and not _is_valid_email(email):
            self._send_error_page("Enter a valid email address.")
            return
        if referral_source and referral_source not in REFERRAL_SOURCES:
            self._send_error_page("Select a valid referral source.")
            return
        if lead_status and lead_status not in LEAD_STATUSES:
            self._send_error_page("Select a valid lead status.")
            return
        if billing_preference and billing_preference not in BILLING_PREFERENCES:
            self._send_error_page("Select a valid billing preference.")
            return
        if preferred_contact_method not in PREFERRED_CONTACT_METHODS:
            self._send_error_page("Select a valid preferred contact method.")
            return
        if start_date and not _is_valid_iso_date(start_date):
            self._send_error_page("Start Date must use a valid date.")
            return
        fields = {
            "first_name": first_name,
            "last_name": last_name,
            "name": f"{first_name} {last_name}",
            "phone": phone,
            "email": email,
            "preferred_contact_method": preferred_contact_method,
            "lead_status": lead_status,
            "referral_source": referral_source,
            "billing_preference": billing_preference,
            "start_date": start_date,
            "notes": _first(form, "notes").strip(),
        }
        record_id = _first(form, "id").strip()
        try:
            if record_id:
                self.application.repository.update_record("customers", record_id, fields)
            else:
                self.application.repository.create_record("customers", fields)
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        self._redirect(_with_notice("/customers", "saved"))

    def _serve_property_list(self, query: dict[str, list[str]]) -> None:
        """Serve property list, optionally filtered by customer."""
        customer_id = _query_first(query, "customer_id")
        properties = self.application.repository.list_records("properties")
        if customer_id:
            properties = [
                prop
                for prop in properties
                if str(prop.get("customer_id")) == customer_id
            ]
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(_property_display_name(prop))}</td>"
            f"<td>{html.escape(str(prop.get('visit_frequency', '')))}</td>"
            f"<td>{html.escape(str(prop.get('parking', '')))}</td>"
            f"<td><a class=\"button secondary\" href=\"/properties/{html.escape(str(prop['id']))}\" "
            f"aria-label=\"View property: {html.escape(_property_display_name(prop))}\">View</a>"
            f"<a class=\"button secondary\" href=\"/properties/{html.escape(str(prop['id']))}/edit\" "
            f"aria-label=\"Edit property: {html.escape(_property_display_name(prop))}\">Edit</a>"
            f"<a class=\"button secondary\" href=\"/hot-tubs?property_id={html.escape(str(prop['id']))}\">Hot tubs</a></td>"
            "</tr>"
            for prop in properties
        )
        new_link = "/properties/new"
        if customer_id:
            new_link += f"?customer_id={html.escape(customer_id)}"
        body = (
            "<div class=\"list-heading\"><h1>Properties</h1>"
            f"<a class=\"button\" href=\"{new_link}\">Add property</a></div>"
            "<div class=\"table-wrap\"><table><caption class=\"sr-only\">Properties</caption><thead><tr><th scope=\"col\">Service address</th><th scope=\"col\">Visit Frequency</th><th scope=\"col\">Parking</th><th scope=\"col\">Actions</th></tr></thead>"
            f"<tbody>{rows or '<tr><td colspan=\"4\">No properties yet.</td></tr>'}</tbody></table></div>"
        )
        self._send_html(HTTPStatus.OK, self._page("Properties", body))

    def _serve_property_detail(self, record_id: str) -> None:
        """Serve a read-only property detail page."""
        record = self.application.repository.get_record("properties", record_id)
        if record is None:
            self._send_error_page("Property not found.", HTTPStatus.NOT_FOUND)
            return
        customer_id = str(record.get("customer_id", ""))
        customer = self.application.repository.get_record("customers", customer_id)
        customer_name = _customer_display_name(customer) if customer else "Not set"
        hot_tubs = [
            tub
            for tub in self.application.repository.list_records("hot_tubs")
            if str(tub.get("property_id")) == record_id
        ]
        hot_tub_links = "".join(
            f"<a class=\"button secondary\" href=\"/hot-tubs/{html.escape(str(tub['id']))}\">"
            f"{html.escape(_hot_tub_display_name(tub))}</a>"
            for tub in hot_tubs
        )
        fields = [
            ("Customer", customer_name),
            ("Site Nickname", str(record.get("site_nickname", ""))),
            ("Visit Frequency", str(record.get("visit_frequency", ""))),
            ("Street Address", str(record.get("street_address", record.get("service_address", "")))),
            ("Street Address 2", str(record.get("street_address_2", ""))),
            ("City", str(record.get("city", ""))),
            ("State", str(record.get("state", "WA"))),
            ("ZIP", str(record.get("zip_code", ""))),
            ("Gate / Lockbox Code", str(record.get("access_code", ""))),
        ]
        if _is_checked(record.get("pets")):
            fields.extend(
                [
                    ("Pets", "Yes"),
                    ("Pets Note", str(record.get("pets_note", ""))),
                ]
            )
        parking = str(record.get("parking", "")).strip()
        if parking:
            fields.append(("Parking", parking))
        if _is_checked(record.get("water_access")):
            fields.extend(
                [
                    ("Water Access", "Yes"),
                    ("Water Access Note", str(record.get("water_access_note", ""))),
                ]
            )
        if _is_checked(record.get("power_access")):
            fields.extend(
                [
                    ("Power Access", "Yes"),
                    ("Power Access Note", str(record.get("power_access_note", ""))),
                ]
            )
        fields.append(("Notes", str(record.get("notes", ""))))
        related = (
            "<section class=\"detail-section\"><h2>Hot Tubs</h2>"
            f"{hot_tub_links or '<p>No hot tubs yet.</p>'}</section>"
        )
        body = _detail_page(
            "Property",
            record_id,
            tuple(fields),
            f"/properties/{record_id}/edit",
            "/properties",
            related,
        )
        self._send_html(HTTPStatus.OK, self._page("Property", body))

    def _serve_property_form(
        self,
        record_id: Optional[str],
        query: dict[str, list[str]],
    ) -> None:
        """Serve create or edit property form."""
        record = self.application.repository.get_record("properties", record_id) if record_id else {}
        if record_id and record is None:
            self._send_error_page("Property not found.", HTTPStatus.NOT_FOUND)
            return
        record = record or {}
        customers = self.application.repository.list_records("customers")
        if not customers:
            self._send_error_page("Add a customer before adding a property.")
            return
        default_customer = str(record.get("customer_id") or _query_first(query, "customer_id") or "")
        options = "".join(
            "<option "
            f"value=\"{html.escape(str(customer['id']))}\""
            f"{' selected' if str(customer['id']) == default_customer else ''}>"
            f"{html.escape(_customer_display_name(customer))}</option>"
            for customer in customers
        )
        visit_frequency = str(record.get("visit_frequency", ""))
        visit_frequency_options = "".join(
            "<option "
            f"value=\"{html.escape(option)}\""
            f"{' selected' if visit_frequency == option else ''}>"
            f"{html.escape(option)}</option>"
            for option in VISIT_FREQUENCIES
        )
        selected_state = str(record.get("state", "WA") or "WA")
        state_options = "".join(
            "<option "
            f"value=\"{html.escape(state_code)}\""
            f"{' selected' if selected_state == state_code else ''}>"
            f"{html.escape(state_code)}</option>"
            for state_code in US_STATES
        )
        body = (
            "<div class=\"list-heading\"><h1>"
            f"{'Edit property' if record_id else 'Add property'}</h1></div>"
            "<form method=\"post\" action=\"/properties/save\" class=\"form-grid\">"
            f"{_csrf_field(self._session())}"
            f"<input type=\"hidden\" name=\"id\" value=\"{html.escape(str(record.get('id', '')))}\">"
            f"<label>Customer<select name=\"customer_id\" required aria-describedby=\"validation-instructions\">{options}</select></label>"
            f"{_text_field('site_nickname', 'Site Nickname', str(record.get('site_nickname', '')))}"
            f"{_text_field('street_address', 'Street Address', str(record.get('street_address', record.get('service_address', ''))), True, 'street-address')}"
            f"{_text_field('street_address_2', 'Street Address 2', str(record.get('street_address_2', '')), False, 'address-line2')}"
            f"{_text_field('city', 'City', str(record.get('city', '')), True, 'address-level2')}"
            f"<label>State<select name=\"state\" required aria-describedby=\"validation-instructions\">{state_options}</select></label>"
            f"{_text_field('zip_code', 'ZIP', str(record.get('zip_code', '')), False, 'postal-code')}"
            f"{_text_field('access_code', 'Gate / Lockbox Code', str(record.get('access_code', '')))}"
            f"{_checkbox_field('pets', 'Pets', _is_checked(record.get('pets')), 'pets_note', str(record.get('pets_note', '')), 'Pets note')}"
            f"{_text_field('parking', 'Parking', str(record.get('parking', '')))}"
            f"<label>Visit Frequency<select name=\"visit_frequency\">"
            "<option value=\"\">Select a frequency</option>"
            f"{visit_frequency_options}</select></label>"
            f"{_checkbox_field('water_access', 'Water Access', _is_checked(record.get('water_access')), 'water_access_note', str(record.get('water_access_note', '')), 'Water access note')}"
            f"{_checkbox_field('power_access', 'Power Access', _is_checked(record.get('power_access')), 'power_access_note', str(record.get('power_access_note', '')), 'Power access note')}"
            f"{_text_area('notes', 'Notes', str(record.get('notes', '')))}"
            "<div class=\"form-actions\"><button type=\"submit\">Save property</button>"
            "<a class=\"button secondary\" href=\"/properties\">Cancel</a>"
            f"{_delete_button('/properties', record_id)}</div></form>"
        )
        self._send_html(HTTPStatus.OK, self._page("Property", body))

    def _save_property(self, form: dict[str, list[str]]) -> None:
        """Create or update a property record."""
        pets_checked = _checkbox_value(form, "pets")
        water_access_checked = _checkbox_value(form, "water_access")
        power_access_checked = _checkbox_value(form, "power_access")
        visit_frequency = _first(form, "visit_frequency").strip()
        if visit_frequency and visit_frequency not in VISIT_FREQUENCIES:
            self._send_error_page("Select a valid visit frequency.")
            return
        street_address = _first(form, "street_address").strip()
        street_address_2 = _first(form, "street_address_2").strip()
        city = _first(form, "city").strip()
        state = _first(form, "state").strip() or "WA"
        zip_code = _first(form, "zip_code").strip()
        if not street_address:
            self._send_error_page("Street Address is required.")
            return
        if not city:
            self._send_error_page("City is required.")
            return
        if state not in US_STATES:
            self._send_error_page("Select a valid State.")
            return
        if zip_code and not _is_valid_zip_code(zip_code):
            self._send_error_page("Enter a valid US ZIP or ZIP+4.")
            return
        fields = {
            "customer_id": _first(form, "customer_id").strip(),
            "site_nickname": _first(form, "site_nickname").strip(),
            "street_address": street_address,
            "street_address_2": street_address_2,
            "city": city,
            "state": state,
            "zip_code": zip_code,
            "service_address": _full_property_address(
                street_address,
                street_address_2,
                city,
                state,
                zip_code,
            ),
            "access_code": _first(form, "access_code").strip(),
            "pets": pets_checked,
            "pets_note": _first(form, "pets_note").strip() if pets_checked else "",
            "parking": _first(form, "parking").strip(),
            "visit_frequency": visit_frequency,
            "water_access": water_access_checked,
            "water_access_note": _first(form, "water_access_note").strip() if water_access_checked else "",
            "power_access": power_access_checked,
            "power_access_note": _first(form, "power_access_note").strip() if power_access_checked else "",
            "notes": _first(form, "notes").strip(),
        }
        record_id = _first(form, "id").strip()
        try:
            if record_id:
                self.application.repository.update_record("properties", record_id, fields)
            else:
                self.application.repository.create_record("properties", fields)
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        self._redirect(_with_notice(f"/properties?customer_id={fields['customer_id']}", "saved"))

    def _serve_hot_tub_list(self, query: dict[str, list[str]]) -> None:
        """Serve hot-tub list, optionally filtered by property."""
        property_id = _query_first(query, "property_id")
        hot_tubs = self.application.repository.list_records("hot_tubs")
        if property_id:
            hot_tubs = [tub for tub in hot_tubs if str(tub.get("property_id")) == property_id]
        properties = {
            str(prop["id"]): str(prop.get("visit_frequency", ""))
            for prop in self.application.repository.list_records("properties")
        }
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(_hot_tub_display_name(tub))}</td>"
            f"<td>{html.escape(str(tub.get('model', '')))}</td>"
            f"<td>{html.escape(properties.get(str(tub.get('property_id')), ''))}</td>"
            f"<td><a class=\"button secondary\" href=\"/hot-tubs/{html.escape(str(tub['id']))}\" "
            f"aria-label=\"View hot tub: {html.escape(_hot_tub_display_name(tub))}\">View</a>"
            f"<a class=\"button secondary\" href=\"/hot-tubs/{html.escape(str(tub['id']))}/edit\" "
            f"aria-label=\"Edit hot tub: {html.escape(_hot_tub_display_name(tub))}\">Edit</a>"
            f"<a class=\"button secondary\" href=\"/visits?hot_tub_id={html.escape(str(tub['id']))}\">Visits</a></td>"
            "</tr>"
            for tub in hot_tubs
        )
        new_link = "/hot-tubs/new"
        if property_id:
            new_link += f"?property_id={html.escape(property_id)}"
        body = (
            "<div class=\"list-heading\"><h1>Hot tubs</h1>"
            f"<a class=\"button\" href=\"{new_link}\">Add hot tub</a></div>"
            "<div class=\"table-wrap\"><table><caption class=\"sr-only\">Hot tubs</caption><thead><tr><th scope=\"col\">Make</th><th scope=\"col\">Model</th><th scope=\"col\">Visit Frequency</th><th scope=\"col\">Actions</th></tr></thead>"
            f"<tbody>{rows or '<tr><td colspan=\"4\">No hot tubs yet.</td></tr>'}</tbody></table></div>"
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Hot tubs", self._blueprint_page("hot_tubs", body)),
        )

    def _serve_hot_tub_detail(self, record_id: str) -> None:
        """Serve a read-only hot-tub detail page."""
        record = self.application.repository.get_record("hot_tubs", record_id)
        if record is None:
            self._send_error_page("Hot tub not found.", HTTPStatus.NOT_FOUND)
            return
        property_id = str(record.get("property_id", ""))
        prop = self.application.repository.get_record("properties", property_id)
        customer = None
        if prop is not None:
            customer = self.application.repository.get_record(
                "customers",
                str(prop.get("customer_id", "")),
            )
        customer_name = _customer_display_name(customer) if customer else "Not set"
        property_name = _property_display_address(prop) if prop else "Not set"
        secondary_sanitizers = record.get("secondary_sanitizers", [])
        if not isinstance(secondary_sanitizers, list):
            secondary_sanitizers = []
        fields = (
            ("Property", property_name),
            ("Customer", customer_name),
            ("Tub Nickname", str(record.get("tub_nickname", ""))),
            ("Make", str(record.get("make", ""))),
            ("Model", str(record.get("model", ""))),
            ("Serial Number", str(record.get("serial_number", ""))),
            ("Year", str(record.get("year", ""))),
            ("Gallons", str(record.get("gallons", ""))),
            ("Primary Sanitizer", str(record.get("primary_sanitizer_type", record.get("sanitizer_type", "")))),
            ("Secondary Sanitizers", ", ".join(str(value) for value in secondary_sanitizers)),
            (
                "Cover Measurements",
                "Width: "
                f"{record.get('cover_width_inches', '')} inches; "
                "Height: "
                f"{record.get('cover_height_inches', '')} inches; "
                "Depth: "
                f"{record.get('cover_depth_inches', '')} inches",
            ),
            ("Warranty Details", str(record.get("warranty_details", ""))),
            ("Notes", str(record.get("notes", ""))),
        )
        related = (
            "<section class=\"detail-section\"><h2>Related Records</h2>"
            f"<a class=\"button secondary\" href=\"/properties/{html.escape(property_id)}\">View Property</a>"
            f"<a class=\"button secondary\" href=\"/visits?hot_tub_id={html.escape(record_id)}\">View Visits</a>"
            "</section>"
        )
        body = _detail_page(
            "Hot Tub",
            record_id,
            fields,
            f"/hot-tubs/{record_id}/edit",
            "/hot-tubs",
            related,
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Hot Tub", self._blueprint_page("hot_tubs", body)),
        )

    def _serve_hot_tub_form(
        self,
        record_id: Optional[str],
        query: dict[str, list[str]],
    ) -> None:
        """Serve create or edit hot-tub form."""
        record = self.application.repository.get_record("hot_tubs", record_id) if record_id else {}
        if record_id and record is None:
            self._send_error_page("Hot tub not found.", HTTPStatus.NOT_FOUND)
            return
        record = record or {}
        properties = self.application.repository.list_records("properties")
        if not properties:
            self._send_error_page("Add a property before adding a hot tub.")
            return
        default_property = str(record.get("property_id") or _query_first(query, "property_id") or "")
        if not default_property and properties:
            default_property = str(properties[0].get("id", ""))
        primary_sanitizer = str(
            record.get(
                "primary_sanitizer_type",
                record.get("sanitizer_type", ""),
            )
            or ""
        )
        primary_sanitizer_options = "".join(
            "<option "
            f"value=\"{html.escape(option)}\""
            f"{' selected' if primary_sanitizer == option else ''}>"
            f"{html.escape(option)}</option>"
            for option in PRIMARY_SANITIZER_TYPES
        )
        secondary_sanitizers = record.get("secondary_sanitizers", [])
        if not isinstance(secondary_sanitizers, list):
            secondary_sanitizers = []
        selected_property = next(
            (
                prop
                for prop in properties
                if str(prop.get("id")) == default_property
            ),
            None,
        )
        selected_customer = None
        if selected_property is not None:
            customer_id = str(selected_property.get("customer_id", ""))
            selected_customer = self.application.repository.get_record(
                "customers",
                customer_id,
            )
        options = "".join(
            "<option "
            f"value=\"{html.escape(str(prop['id']))}\""
            f"{' selected' if str(prop['id']) == default_property else ''}"
            f" data-customer-name=\"{html.escape(_property_customer_name(self.application.repository, prop))}\""
            f" data-customer-phone=\"{html.escape(_property_customer_field(self.application.repository, prop, 'phone'))}\""
            f" data-customer-email=\"{html.escape(_property_customer_field(self.application.repository, prop, 'email'))}\""
            f" data-customer-preferred=\"{html.escape(_property_customer_field(self.application.repository, prop, 'preferred_contact_method'))}\""
            f" data-customer-lead-status=\"{html.escape(_property_customer_field(self.application.repository, prop, 'lead_status'))}\""
            f" data-customer-billing=\"{html.escape(_property_customer_field(self.application.repository, prop, 'billing_preference'))}\""
            ">"
            f"{html.escape(_property_display_address(prop))}</option>"
            for prop in properties
        )
        body = (
            "<div class=\"list-heading\"><h1>"
            f"{'Edit hot tub' if record_id else 'Add hot tub'}</h1></div>"
            f"{_customer_context_card(selected_customer)}"
            "<form method=\"post\" action=\"/hot-tubs/save\" class=\"form-grid\">"
            f"{_csrf_field(self._session())}"
            f"<input type=\"hidden\" name=\"id\" value=\"{html.escape(str(record.get('id', '')))}\">"
            f"<label>Property<select id=\"hot-tub-property\" name=\"property_id\" required>{options}</select></label>"
            f"{_text_field('tub_nickname', 'Tub Nickname', str(record.get('tub_nickname', '')))}"
            f"{_text_field('make', 'Make', str(record.get('make', '')))}"
            f"{_text_field('model', 'Model', str(record.get('model', '')))}"
            f"{_text_field('serial_number', 'Serial number', str(record.get('serial_number', '')))}"
            f"{_text_field('year', 'Year', str(record.get('year', '')))}"
            f"{_text_field('gallons', 'Gallons', str(record.get('gallons', '')))}"
            f"<label>Primary Sanitizer Type<select name=\"primary_sanitizer_type\">"
            "<option value=\"\">Select a primary sanitizer</option>"
            f"{primary_sanitizer_options}</select></label>"
            "<fieldset class=\"secondary-sanitizers\"><legend>Secondary Sanitizer Type</legend>"
            + "".join(
                _simple_checkbox_field(
                    "secondary_sanitizers",
                    option,
                    option in secondary_sanitizers,
                )
                for option in SECONDARY_SANITIZER_TYPES
            )
            + "</fieldset>"
            "<fieldset class=\"cover-dimensions\"><legend>Cover Measurements (inches)</legend>"
            f"{_number_field('cover_width_inches', 'Width', str(record.get('cover_width_inches', '')), '0', '', '0.1')}"
            f"{_number_field('cover_height_inches', 'Height', str(record.get('cover_height_inches', '')), '0', '', '0.1')}"
            f"{_number_field('cover_depth_inches', 'Depth', str(record.get('cover_depth_inches', '')), '0', '', '0.1')}"
            "</fieldset>"
            f"{_text_field('warranty_details', 'Warranty details', str(record.get('warranty_details', '')))}"
            f"{_text_area('notes', 'Notes', str(record.get('notes', '')))}"
            "<div class=\"form-actions\"><button type=\"submit\">Save hot tub</button>"
            "<a class=\"button secondary\" href=\"/hot-tubs\">Cancel</a>"
            f"{_delete_button('/hot-tubs', record_id)}</div></form>"
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Hot tub", self._blueprint_page("hot_tubs", body)),
        )

    def _save_hot_tub(self, form: dict[str, list[str]]) -> None:
        """Create or update a hot-tub record."""
        primary_sanitizer = _first(form, "primary_sanitizer_type").strip()
        if primary_sanitizer and primary_sanitizer not in PRIMARY_SANITIZER_TYPES:
            self._send_error_page("Select a valid primary sanitizer type.")
            return
        submitted_secondary_sanitizers = form.get("secondary_sanitizers", [])
        if any(
            sanitizer not in SECONDARY_SANITIZER_TYPES
            for sanitizer in submitted_secondary_sanitizers
        ):
            self._send_error_page("Select a valid secondary sanitizer type.")
            return
        secondary_sanitizers = [
            sanitizer
            for sanitizer in SECONDARY_SANITIZER_TYPES
            if sanitizer in submitted_secondary_sanitizers
        ]
        cover_width = _first(form, "cover_width_inches").strip()
        cover_height = _first(form, "cover_height_inches").strip()
        cover_depth = _first(form, "cover_depth_inches").strip()
        cover_dimensions = (
            cover_width,
            cover_height,
            cover_depth,
        )
        if any(
            value and not _is_valid_positive_dimension(value)
            for value in cover_dimensions
        ):
            self._send_error_page("Cover dimensions must be positive inch values.")
            return
        fields = {
            "property_id": _first(form, "property_id").strip(),
            "tub_nickname": _first(form, "tub_nickname").strip(),
            "make": _first(form, "make").strip(),
            "model": _first(form, "model").strip(),
            "serial_number": _first(form, "serial_number").strip(),
            "year": _first(form, "year").strip(),
            "gallons": _first(form, "gallons").strip(),
            "primary_sanitizer_type": primary_sanitizer,
            "secondary_sanitizers": secondary_sanitizers,
            "cover_width_inches": cover_width,
            "cover_height_inches": cover_height,
            "cover_depth_inches": cover_depth,
            "warranty_details": _first(form, "warranty_details").strip(),
            "notes": _first(form, "notes").strip(),
        }
        record_id = _first(form, "id").strip()
        try:
            if record_id:
                self.application.repository.update_record("hot_tubs", record_id, fields)
            else:
                self.application.repository.create_record("hot_tubs", fields)
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        self._redirect(_with_notice(f"/hot-tubs?property_id={fields['property_id']}", "saved"))

    def _serve_visit_list(self, query: dict[str, list[str]]) -> None:
        """Serve visit history, optionally filtered by hot tub."""
        hot_tub_id = _query_first(query, "hot_tub_id")
        visits = self.application.repository.list_records("visits")
        if hot_tub_id:
            visits = [visit for visit in visits if str(visit.get("hot_tub_id")) == hot_tub_id]
        visits.sort(
            key=lambda visit: (str(visit.get("date", "")), str(visit.get("time", ""))),
            reverse=True,
        )
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(visit.get('date', '')))}</td>"
            f"<td>{html.escape(str(visit.get('time', '')))}</td>"
            f"<td>{html.escape(str(visit.get('status', '')))}</td>"
            f"<td><a class=\"button secondary\" href=\"/visits/{html.escape(str(visit['id']))}\" "
            f"aria-label=\"View visit on {html.escape(str(visit.get('date', '')))} at {html.escape(str(visit.get('time', '')))}\">View</a>"
            f"<a class=\"button secondary\" href=\"/visits/{html.escape(str(visit['id']))}/edit\" "
            f"aria-label=\"Edit visit on {html.escape(str(visit.get('date', '')))} at {html.escape(str(visit.get('time', '')))}\">Edit</a></td>"
            "</tr>"
            for visit in visits
        )
        new_link = "/visits/new"
        if hot_tub_id:
            new_link += f"?hot_tub_id={html.escape(hot_tub_id)}"
        body = (
            "<div class=\"list-heading\"><h1>Visits</h1>"
            f"<a class=\"button\" href=\"{new_link}\">Add visit</a></div>"
            "<div class=\"table-wrap\"><table><caption class=\"sr-only\">Visits</caption><thead><tr><th scope=\"col\">Date</th><th scope=\"col\">Time</th><th scope=\"col\">Status</th><th scope=\"col\">Actions</th></tr></thead>"
            f"<tbody>{rows or '<tr><td colspan=\"4\">No visits yet.</td></tr>'}</tbody></table></div>"
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Visits", self._blueprint_page("visits", body)),
        )

    def _serve_visit_detail(self, record_id: str) -> None:
        """Serve a read-only visit detail page."""
        record = self.application.repository.get_record("visits", record_id)
        if record is None:
            self._send_error_page("Visit not found.", HTTPStatus.NOT_FOUND)
            return
        hot_tub_id = str(record.get("hot_tub_id", ""))
        hot_tub = self.application.repository.get_record("hot_tubs", hot_tub_id)
        hot_tub_name = (
            f"{hot_tub.get('make', '')} {hot_tub.get('model', '')}".strip()
            if hot_tub
            else "Not set"
        )
        service_sku = str(record.get("service_sku", "")).strip()
        service_label = service_sku.replace("_", " ").title() if service_sku else "Not set"
        billable_value = record.get("billable_value")
        billable_label = "Not set"
        if isinstance(billable_value, (int, float)) and not isinstance(billable_value, bool):
            billable_label = f"${float(billable_value):,.2f}"
        fields = (
            ("Date", str(record.get("date", ""))),
            ("Time", str(record.get("time", ""))),
            ("Status", str(record.get("status", ""))),
            ("Service/SKU", service_label),
            ("Billable Value", billable_label),
            ("pH Value", str(record.get("ph_value", ""))),
            ("Free Chlorine (FC)", str(record.get("free_chlorine", ""))),
            ("Total Chlorine (TC)", str(record.get("total_chlorine", ""))),
            ("Total Alkalinity (TA)", str(record.get("total_alkalinity", ""))),
            ("Water Temperature (°F)", str(record.get("water_temperature", ""))),
            ("Calcium Hardness (CH)", str(record.get("calcium_hardness", ""))),
            ("Work Notes", str(record.get("work_notes", ""))),
            ("Task Checklist", str(record.get("task_checklist", ""))),
            ("Timestamp", str(record.get("timestamp", ""))),
            ("Hot Tub", hot_tub_name),
        )
        related = (
            "<section class=\"detail-section\"><h2>Related Records</h2>"
            f"<a class=\"button secondary\" href=\"/hot-tubs/{html.escape(hot_tub_id)}\">View Hot Tub</a>"
            f"<a class=\"button secondary\" href=\"/properties/{html.escape(str(record.get('property_id', '')))}\">View Property</a>"
            f"<a class=\"button secondary\" href=\"/customers/{html.escape(str(record.get('customer_id', '')))}\">View Customer</a>"
            "</section>"
        )
        body = _detail_page(
            "Visit",
            record_id,
            fields,
            f"/visits/{record_id}/edit",
            "/visits",
            related,
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Visit", self._blueprint_page("visits", body)),
        )

    def _serve_visit_form(
        self,
        record_id: Optional[str],
        query: dict[str, list[str]],
    ) -> None:
        """Serve a phone-first visit create or edit form."""
        record = self.application.repository.get_record("visits", record_id) if record_id else {}
        if record_id and record is None:
            self._send_error_page("Visit not found.", HTTPStatus.NOT_FOUND)
            return
        record = record or {}
        hot_tubs = self.application.repository.list_records("hot_tubs")
        if not hot_tubs:
            self._send_error_page("Add a property and hot tub before adding a visit.")
            return
        default_hot_tub = str(record.get("hot_tub_id") or _query_first(query, "hot_tub_id") or "")
        hot_tub_options = "".join(
            "<option "
            f"value=\"{html.escape(str(tub['id']))}\""
            f"{' selected' if str(tub['id']) == default_hot_tub else ''}>"
            f"{html.escape(str(tub.get('make', ''))) } "
            f"{html.escape(str(tub.get('model', '')))}</option>"
            for tub in hot_tubs
        )

        if not record_id and default_hot_tub:
            previous_visit = self._previous_visit(default_hot_tub)
            if previous_visit:
                record = {
                    "hot_tub_id": default_hot_tub,
                    "date": _today_string(),
                    "time": _now_time_string(),
                    "status": "Scheduled",
                    "service_sku": previous_visit.get("service_sku", ""),
                    "ph_value": previous_visit.get("ph_value", ""),
                    "free_chlorine": previous_visit.get("free_chlorine", ""),
                    "total_chlorine": previous_visit.get("total_chlorine", ""),
                    "total_alkalinity": previous_visit.get("total_alkalinity", ""),
                    "water_temperature": previous_visit.get("water_temperature", ""),
                    "calcium_hardness": previous_visit.get("calcium_hardness", ""),
                    "work_notes": "",
                }

        status_values = ("Scheduled", "In progress", "Completed", "Cancelled")
        status_options = "".join(
            "<option "
            f"value=\"{html.escape(status)}\""
            f"{' selected' if str(record.get('status', 'Scheduled')) == status else ''}>"
            f"{html.escape(status)}</option>"
            for status in status_values
        )
        selected_service_sku = str(record.get("service_sku", "")).strip()
        service_options = "".join(
            "<option "
            f"value=\"{html.escape(sku)}\""
            f"{' selected' if sku == selected_service_sku else ''}>"
            f"{html.escape(sku.replace('_', ' ').title())} - ${float(price):,.2f}</option>"
            for sku, price in sorted(self.application.service_prices.items())
            if _is_valid_service_price(price)
        )
        body = (
            "<div class=\"list-heading\"><h1>"
            f"{'Edit visit' if record_id else 'Add visit'}</h1></div>"
            "<form method=\"post\" action=\"/visits/save\" class=\"form-grid visit-form\">"
            f"{_csrf_field(self._session())}"
            f"<input type=\"hidden\" name=\"id\" value=\"{html.escape(str(record.get('id', '')))}\">"
            f"<label>Hot tub<select name=\"hot_tub_id\" required>{hot_tub_options}</select></label>"
            f"{_date_field('date', 'Date', str(record.get('date', _today_string())), True)}"
            f"{_time_field('time', 'Time', str(record.get('time', _now_time_string())), True)}"
            f"<label>Status<select name=\"status\">{status_options}</select></label>"
            f"<label>Service/SKU<select name=\"service_sku\" required>"
            "<option value=\"\">Select a service</option>"
            f"{service_options}</select></label>"
            f"{_number_field('ph_value', 'pH Value', str(record.get('ph_value', '')), '0', '14', '0.1', 'Typical 7.2-7.6')}"
            f"{_number_field('free_chlorine', 'Free Chlorine (FC) ppm', str(record.get('free_chlorine', '')), '0', '', '0.1', 'Pool 1-3; spa 2-4 ppm')}"
            f"{_number_field('total_chlorine', 'Total Chlorine (TC) ppm', str(record.get('total_chlorine', '')), '0', '', '0.1', 'Example 3.0 ppm')}"
            f"{_number_field('total_alkalinity', 'Total Alkalinity (TA) ppm', str(record.get('total_alkalinity', '')), '0', '', '1', 'Typical 80-120 ppm')}"
            f"{_number_field('water_temperature', 'Water Temperature (°F)', str(record.get('water_temperature', '')), '-50', '220', '0.1', 'Example 102°F')}"
            f"{_number_field('calcium_hardness', 'Calcium Hardness (CH) ppm', str(record.get('calcium_hardness', '')), '0', '', '1', 'Typical 150-250 ppm')}"
            f"{_text_area('work_notes', 'Work notes', str(record.get('work_notes', '')))}"
            "<div class=\"form-actions\"><button type=\"submit\">Save visit</button>"
            "<a class=\"button secondary\" href=\"/visits\">Cancel</a>"
            f"{_delete_button('/visits', record_id)}</div></form>"
        )
        self._send_html(
            HTTPStatus.OK,
            self._page("Visit", self._blueprint_page("visits", body)),
        )

    def _save_visit(self, form: dict[str, list[str]]) -> None:
        """Create or update a timestamped visit without overwriting history."""
        hot_tub_id = _first(form, "hot_tub_id").strip()
        hot_tub = self.application.repository.get_record("hot_tubs", hot_tub_id)
        if hot_tub is None:
            self._send_error_page("Hot tub not found.")
            return
        service_sku = _first(form, "service_sku").strip()
        if not service_sku:
            self._send_error_page("Service/SKU is required.")
            return
        service_price = self.application.service_prices.get(service_sku)
        if service_price is None or not _is_valid_service_price(service_price):
            self._send_error_page("Select a valid service/SKU.")
            return
        billable_value = float(service_price)
        property_id = str(hot_tub.get("property_id", ""))
        prop = self.application.repository.get_record("properties", property_id)
        if prop is None:
            self._send_error_page("Property not found.")
            return
        customer_id = str(prop.get("customer_id", ""))
        date_value = _first(form, "date").strip() or _today_string()
        time_value = _first(form, "time").strip() or _now_time_string()
        if not _is_valid_iso_date(date_value):
            self._send_error_page("Visit Date must use a valid date.")
            return
        if not _is_valid_time(time_value):
            self._send_error_page("Visit Time must use a valid time.")
            return
        ph_value = _first(form, "ph_value").strip()
        if ph_value and not _is_valid_ph_value(ph_value):
            self._send_error_page("pH Value must be between 0.0 and 14.0.")
            return
        chemistry_fields = {
            "free_chlorine": _first(form, "free_chlorine").strip(),
            "total_chlorine": _first(form, "total_chlorine").strip(),
            "total_alkalinity": _first(form, "total_alkalinity").strip(),
            "water_temperature": _first(form, "water_temperature").strip(),
            "calcium_hardness": _first(form, "calcium_hardness").strip(),
        }
        for field_name, field_value in chemistry_fields.items():
            if field_value and not _is_valid_numeric_reading(field_value):
                field_label = {
                    "free_chlorine": "Free Chlorine",
                    "total_chlorine": "Total Chlorine",
                    "total_alkalinity": "Total Alkalinity",
                    "water_temperature": "Water Temperature",
                    "calcium_hardness": "Calcium Hardness",
                }[field_name]
                self._send_error_page(f"{field_label} must be a valid number.")
                return
        fields = {
            "hot_tub_id": hot_tub_id,
            "property_id": property_id,
            "customer_id": customer_id,
            "date": date_value,
            "time": time_value,
            "status": _first(form, "status").strip(),
            "service_sku": service_sku,
            "billable_value": billable_value,
            "ph_value": ph_value,
            **chemistry_fields,
            "work_notes": _first(form, "work_notes").strip(),
            "timestamp": _utc_timestamp(),
        }
        record_id = _first(form, "id").strip()
        try:
            if record_id:
                existing = self.application.repository.get_record("visits", record_id)
                if existing is None:
                    raise KeyError("Visit not found")
                fields["timestamp"] = str(existing.get("timestamp") or fields["timestamp"])
                self.application.repository.update_record("visits", record_id, fields)
            else:
                self.application.repository.create_record("visits", fields)
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        self._redirect(_with_notice(f"/visits?hot_tub_id={hot_tub_id}", "saved"))

    def _previous_visit(self, hot_tub_id: str) -> Optional[dict[str, object]]:
        """Return the newest prior visit for prefill, never as an update target."""
        visits = [
            visit
            for visit in self.application.repository.list_records("visits")
            if str(visit.get("hot_tub_id")) == hot_tub_id
        ]
        visits.sort(
            key=lambda visit: (
                str(visit.get("timestamp", "")),
                str(visit.get("date", "")),
                str(visit.get("time", "")),
            ),
            reverse=True,
        )
        if visits:
            return visits[0]
        return None

    def _delete_record(
        self,
        entity_name: str,
        record_id: str,
        redirect_path: str,
        form: dict[str, list[str]],
        entity_label: str,
    ) -> None:
        """Delete a record after explicit confirmation, protecting child relationships."""
        if _first(form, "confirm_delete") != "yes":
            self._serve_delete_confirmation(record_id, redirect_path, entity_label)
            return
        try:
            self.application.repository.delete_record(entity_name, record_id)
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        self._redirect(_with_notice(redirect_path, "deleted"))

    def _serve_delete_confirmation(
        self,
        record_id: str,
        redirect_path: str,
        entity_label: str,
    ) -> None:
        """Ask the user to confirm a destructive delete before submitting it."""
        session = self._session()
        if session is None:
            self._redirect("/login")
            return
        escaped_id = html.escape(record_id)
        body = (
            f"<h1>Delete this {html.escape(entity_label)}?</h1>"
            f"<p>This permanently removes the {html.escape(entity_label)} record and cannot be undone.</p>"
            f"<form method=\"post\" action=\"{html.escape(redirect_path)}/{escaped_id}/delete\" class=\"form-grid\">"
            f"{_csrf_field(session)}"
            "<input type=\"hidden\" name=\"confirm_delete\" value=\"yes\">"
            "<button type=\"submit\" class=\"danger\">Confirm delete</button>"
            "</form>"
            f"<p><a class=\"button secondary\" href=\"{html.escape(redirect_path)}/{escaped_id}\">Cancel</a></p>"
        )
        self._send_html(HTTPStatus.OK, self._page("Confirm delete", body))

    def _authenticated_username(self) -> Optional[str]:
        """Return the username for a live session."""
        token = self._session_token()
        session = self.application.session_store.get(token)
        if session is None:
            return None
        return session.username

    def _session_token(self) -> str:
        """Return the session token from the request cookie."""
        cookie_header = self.headers.get("Cookie", "")
        for cookie_part in cookie_header.split(";"):
            name, separator, value = cookie_part.strip().partition("=")
            if separator and name == "spa_manager_session":
                return value
        return ""

    def _session(self) -> Optional[object]:
        """Return the live session object for CSRF checks."""
        return self.application.session_store.get(self._session_token())

    def _valid_csrf(self, form: dict[str, list[str]]) -> bool:
        """Compare submitted CSRF token with the live session token."""
        session = self._session()
        if session is None:
            return False
        submitted_token = _first(form, "csrf_token")
        return bool(submitted_token) and secrets.compare_digest(
            submitted_token,
            getattr(session, "csrf_token"),
        )

    def _parse_post_form(self) -> dict[str, list[str]]:
        """Parse a bounded URL-encoded form request."""
        content_length_text = self.headers.get("Content-Length", "0")
        try:
            content_length = int(content_length_text)
        except ValueError:
            return {}
        if content_length > 1_000_000:
            return {}
        request_body = self.rfile.read(content_length)
        return parse_qs(request_body.decode("utf-8"), keep_blank_values=True)

    def _send_error_page(
        self,
        message: str,
        status: HTTPStatus = HTTPStatus.BAD_REQUEST,
    ) -> None:
        """Send a validated, escaped error page."""
        body = (
            f'<p role="alert" aria-describedby="validation-instructions" '
            f'class="notice error">{html.escape(message)}</p>'
            "<p><a class=\"button secondary\" href=\"/dashboard\">Return to dashboard</a></p>"
        )
        self._send_html(status, self._page("Error", body))

    def _send_json(self, payload: dict[str, object]) -> None:
        """Send a JSON response."""
        import json

        encoded_payload = json.dumps(payload).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded_payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded_payload)

    def _serve_stylesheet(self) -> None:
        """Serve the static stylesheet."""
        stylesheet = STATIC_DIRECTORY / "styles.css"
        if not stylesheet.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        encoded_stylesheet = stylesheet.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/css; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded_stylesheet)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded_stylesheet)

    def _serve_script(self) -> None:
        """Serve the lightweight UI script."""
        script = STATIC_DIRECTORY / "app.js"
        if not script.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        encoded_script = script.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded_script)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded_script)

    def _send_html(self, status: HTTPStatus, body: str) -> None:
        """Send an HTML response with basic security headers."""
        encoded_body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded_body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(encoded_body)

    def _redirect(self, location: str) -> None:
        """Send a safe see-other redirect."""
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.end_headers()

    def _load_template(self, template_name: str) -> str:
        """Load and render a public HTML template."""
        template_path = TEMPLATES_DIRECTORY / template_name
        if not template_path.exists():
            return self._page("Error", "<p>Template not found.</p>")
        return template_path.read_text(encoding="utf-8")

    def _blueprint_page(self, template_directory: str, content: str) -> str:
        """Render feature content through its blueprint-owned template."""
        template_path = (
            TEMPLATES_DIRECTORY
            / template_directory
            / "page.html"
        )
        if not template_path.exists():
            return content
        template = template_path.read_text(encoding="utf-8")
        return template.replace("{{CONTENT}}", content)

    def _page(self, title: str, content: str) -> str:
        """Render the authenticated application shell."""
        template_path = TEMPLATES_DIRECTORY / "base.html"
        if template_path.exists():
            template = template_path.read_text(encoding="utf-8")
        else:
            template = (
                "<!doctype html><html><head><meta charset=\"utf-8\"><title>{{TITLE}}</title>"
                "<link rel=\"stylesheet\" href=\"/static/styles.css\"></head>"
                "<body><main>{{CONTENT}}</main></body></html>"
            )
        current_path = urlparse(self.path).path
        for key, href in NAV_ITEMS:
            template = template.replace(
                f"{{{{CURRENT_{key}}}}}",
                _current_nav_attribute(current_path, href),
            )
        notice_html = self._notice_html()
        return (
            template.replace("{{TITLE}}", html.escape(title))
            .replace(
                "{{CONTENT}}",
                '<p id="validation-instructions" class="sr-only">'
                "Please correct the indicated field.</p>"
                + notice_html
                + content,
            )
        )

    def _notice_html(self) -> str:
        """Render a whitelisted success notice from the query string."""
        query = parse_qs(urlparse(self.path).query)
        message = NOTICE_MESSAGES.get(_query_first(query, "notice"))
        if message is None:
            return ""
        return f"<p role=\"status\" class=\"notice\">{html.escape(message)}</p>"


def _with_notice(location: str, notice: str) -> str:
    """Append a whitelisted notice key to a redirect location."""
    separator = "&" if "?" in location else "?"
    return f"{location}{separator}{urlencode({'notice': notice})}"


def _current_nav_attribute(current_path: str, href: str) -> str:
    """Return aria-current for the navigation link matching the request path."""
    if current_path == href or current_path.startswith(f"{href}/"):
        return " aria-current=\"page\""
    return ""


def _first(form: dict[str, list[str]], name: str) -> str:
    """Return the first form value or an empty string."""
    values = form.get(name)
    if not values:
        return ""
    return values[0]


def _query_first(query: dict[str, list[str]], name: str) -> str:
    """Return the first query-string value or an empty string."""
    values = query.get(name)
    if not values:
        return ""
    return values[0]


def _today_string() -> str:
    """Return today's ISO date."""
    from datetime import date

    return date.today().isoformat()


def _now_time_string() -> str:
    """Return the current local time in 24-hour HH:MM format."""
    from datetime import datetime

    return datetime.now().strftime("%H:%M")


def _utc_timestamp() -> str:
    """Return an ISO-8601 UTC timestamp."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _detail_page(
    title: str,
    record_id: str,
    fields: tuple[tuple[str, str], ...],
    edit_path: str,
    back_path: str,
    related: str = "",
) -> str:
    """Render a read-only record detail page."""
    field_items = "".join(
        "<div>"
        f"<dt>{html.escape(label)}</dt>"
        f"<dd>{html.escape(str(value).strip() or 'Not set')}</dd>"
        "</div>"
        for label, value in fields
    )
    return (
        f"<div class=\"list-heading\"><h1>{html.escape(title)} Details</h1>"
        "<div>"
        f"<a class=\"button secondary\" href=\"{html.escape(back_path)}\">Back</a>"
        f"<a class=\"button\" href=\"{html.escape(edit_path)}\">Edit</a>"
        "</div></div>"
        "<section class=\"detail-section\">"
        f"<dl class=\"detail-grid\">{field_items}</dl>"
        "</section>"
        f"{related}"
    )


def _summary_card(title: str, count: int, link: str) -> str:
    """Render a dashboard summary card."""
    return (
        f"<a class=\"summary-card\" href=\"{html.escape(link)}\">"
        f"<strong>{html.escape(str(count))}</strong><span>{html.escape(title)}</span></a>"
    )


def _visit_summary(visits: list[dict[str, object]], empty_message: str) -> str:
    """Render a compact visit summary list."""
    if not visits:
        return f"<p>{html.escape(empty_message)}</p>"
    items = "".join(
        "<li>"
        f"<strong>{html.escape(str(visit.get('time', '')))}</strong> "
        f"{html.escape(str(visit.get('status', '')))} "
        f"<a href=\"/visits/{html.escape(str(visit['id']))}/edit\" "
        f"aria-label=\"Edit visit on {html.escape(str(visit.get('date', '')))} at "
        f"{html.escape(str(visit.get('time', '')))}\">Edit</a>"
        "</li>"
        for visit in visits
    )
    return f"<ul class=\"compact-list\">{items}</ul>"


def _csrf_field(session: object) -> str:
    """Render a hidden CSRF field."""
    if session is None:
        return ""
    return (
        "<input type=\"hidden\" name=\"csrf_token\" value=\""
        f"{html.escape(str(getattr(session, 'csrf_token', '')))}\">"
    )


def _text_field(
    name: str,
    label: str,
    value: str,
    required: bool = False,
    autocomplete: str = "",
) -> str:
    """Render a text input with label."""
    required_attribute = " required" if required else ""
    described_by_attribute = (
        ' aria-describedby="validation-instructions"'
        if required
        else ""
    )
    autocomplete_attribute = (
        f' autocomplete="{html.escape(autocomplete)}"'
        if autocomplete
        else ""
    )
    return (
        f"<label>{html.escape(label)}"
        f"<input type=\"text\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(value)}\"{required_attribute}"
        f"{autocomplete_attribute}{described_by_attribute}></label>"
    )


def _phone_field(
    name: str,
    label: str,
    value: str,
) -> str:
    """Render a phone input with basic browser validation."""
    return (
        f"<label>{html.escape(label)}"
        f"<input type=\"tel\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(value)}\" autocomplete=\"tel\" "
        'aria-describedby="validation-instructions" '
        "pattern=\"[0-9+(). -]{7,20}\" "
        "title=\"Enter 7 to 15 digits, with optional +, parentheses, spaces, or hyphen separators\"></label>"
    )


def _email_field(
    name: str,
    label: str,
    value: str,
) -> str:
    """Render an email input with browser validation."""
    return (
        f"<label>{html.escape(label)}"
        f"<input type=\"email\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(value)}\" autocomplete=\"email\" "
        'aria-describedby="validation-instructions"></label>'
    )


def _date_field(
    name: str,
    label: str,
    value: str,
    required: bool = False,
) -> str:
    """Render a native date input."""
    required_attribute = " required" if required else ""
    return (
        f"<label>{html.escape(label)}"
        f"<input type=\"date\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(value)}\"{required_attribute} "
        'aria-describedby="validation-instructions"></label>'
    )


def _time_field(
    name: str,
    label: str,
    value: str,
    required: bool = False,
) -> str:
    """Render a native time input."""
    required_attribute = " required" if required else ""
    return (
        f"<label>{html.escape(label)}"
        f"<input type=\"time\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(value)}\"{required_attribute} "
        'aria-describedby="validation-instructions"></label>'
    )


def _number_field(
    name: str,
    label: str,
    value: str,
    minimum: str,
    maximum: str,
    step: str,
    placeholder: str = "",
) -> str:
    """Render a numeric input with inclusive browser limits."""
    maximum_attribute = (
        f" max=\"{html.escape(maximum)}\""
        if maximum
        else ""
    )
    placeholder_attribute = (
        f" placeholder=\"{html.escape(placeholder)}\""
        if placeholder
        else ""
    )
    return (
        f"<label>{html.escape(label)}"
        f"<input type=\"number\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(value)}\" min=\"{html.escape(minimum)}\" "
        f"{maximum_attribute}{placeholder_attribute} step=\"{html.escape(step)}\" "
        'aria-describedby="validation-instructions"></label>'
    )


def _customer_display_name(customer: dict[str, object]) -> str:
    """Return a customer display name with legacy JSON compatibility."""
    first_name = str(customer.get("first_name", "")).strip()
    last_name = str(customer.get("last_name", "")).strip()
    if first_name or last_name:
        return f"{first_name} {last_name}".strip()
    return str(customer.get("name", "")).strip()


def _property_customer_name(
    repository: JsonRepository,
    prop: dict[str, object],
) -> str:
    """Return the customer name linked to a property."""
    customer_id = str(prop.get("customer_id", "")).strip()
    customer = repository.get_record("customers", customer_id)
    if customer is None:
        return "Not set"
    name = _customer_display_name(customer)
    return name or "Not set"


def _property_customer_field(
    repository: JsonRepository,
    prop: dict[str, object],
    field_name: str,
) -> str:
    """Return one display field for the customer linked to a property."""
    customer_id = str(prop.get("customer_id", "")).strip()
    customer = repository.get_record("customers", customer_id)
    if customer is None:
        return "Not set"
    value = str(customer.get(field_name, "")).strip()
    return value or "Not set"


def _customer_context_card(
    customer: dict[str, object] | None,
) -> str:
    """Render read-only customer context for a hot-tub form."""
    if customer is None:
        name = "Not set"
        phone = "Not set"
        email = "Not set"
        preferred_contact = "Not set"
        lead_status = "Not set"
        billing_preference = "Not set"
    else:
        name = _customer_display_name(customer) or "Not set"
        phone = str(customer.get("phone", "")).strip() or "Not set"
        email = str(customer.get("email", "")).strip() or "Not set"
        preferred_contact = str(
            customer.get("preferred_contact_method")
            or customer.get("preferred_contact")
            or ""
        ).strip() or "Not set"
        lead_status = str(
            customer.get("lead_status")
            or customer.get("status")
            or ""
        ).strip() or "Not set"
        billing_preference = str(
            customer.get("billing_preference", "")
        ).strip() or "Not set"
    return (
        "<section id=\"hot-tub-customer-context\" class=\"customer-context-card\" "
        "aria-live=\"polite\" aria-atomic=\"true\">"
        "<p class=\"sr-only\" data-customer-context-status></p>"
        "<div class=\"customer-context-heading\"><h2>Customer Information</h2></div>"
        "<dl>"
        f"<div><dt>Name</dt><dd data-customer-field=\"name\">{html.escape(name)}</dd></div>"
        f"<div><dt>Phone</dt><dd data-customer-field=\"phone\">{html.escape(phone)}</dd></div>"
        f"<div><dt>Email</dt><dd data-customer-field=\"email\">{html.escape(email)}</dd></div>"
        f"<div><dt>Preferred Contact</dt><dd data-customer-field=\"preferred\">{html.escape(preferred_contact)}</dd></div>"
        f"<div><dt>Lead Status</dt><dd data-customer-field=\"lead-status\">{html.escape(lead_status)}</dd></div>"
        f"<div><dt>Billing Preference</dt><dd data-customer-field=\"billing\">{html.escape(billing_preference)}</dd></div>"
        "</dl></section>"
    )


def _property_display_address(prop: dict[str, object]) -> str:
    """Return a concise property address for lists and selectors."""
    site_nickname = str(prop.get("site_nickname", "")).strip()
    street_address = str(prop.get("street_address", "")).strip()
    city = str(prop.get("city", "")).strip()
    state = str(prop.get("state", "")).strip()
    zip_code = str(prop.get("zip_code", "")).strip()
    address = ""
    if street_address:
        address_parts = [street_address]
        city_state_zip = " ".join(
            part
            for part in (city, f"{state} {zip_code}".strip())
            if part
        )
        if city_state_zip:
            address_parts.append(city_state_zip)
        address = ", ".join(address_parts)
    else:
        address = str(prop.get("service_address", "")).strip()
    if site_nickname:
        return f"{site_nickname} — {address}" if address else site_nickname
    return address


def _property_display_name(prop: dict[str, object]) -> str:
    """Return a property nickname or address fallback."""
    site_nickname = str(prop.get("site_nickname", "")).strip()
    if site_nickname:
        return site_nickname
    return _property_display_address(prop)


def _hot_tub_display_name(tub: dict[str, object]) -> str:
    """Return a hot-tub nickname or make/model fallback."""
    tub_nickname = str(tub.get("tub_nickname", "")).strip()
    if tub_nickname:
        return tub_nickname
    make_model = " ".join(
        part
        for part in (
            str(tub.get("make", "")).strip(),
            str(tub.get("model", "")).strip(),
        )
        if part
    )
    return make_model or "Hot Tub"


def _full_property_address(
    street_address: str,
    street_address_2: str,
    city: str,
    state: str,
    zip_code: str,
) -> str:
    """Build a compatibility display string for legacy property consumers."""
    address_lines = [street_address]
    if street_address_2:
        address_lines.append(street_address_2)
    address_lines.append(" ".join(part for part in (city, state, zip_code) if part))
    return ", ".join(part for part in address_lines if part)


def _is_valid_phone(phone: str) -> bool:
    """Return whether a phone value contains 7 to 15 digits."""
    digits = re.sub(r"\D", "", phone)
    allowed_characters = re.fullmatch(r"[0-9+(). -]+", phone)
    return allowed_characters is not None and 7 <= len(digits) <= 15


def _is_valid_email(email: str) -> bool:
    """Return whether an email value passes a basic format check."""
    return re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) is not None


def _is_valid_iso_date(date_value: str) -> bool:
    """Return whether a date value is a valid ISO-8601 date."""
    from datetime import date

    try:
        date.fromisoformat(date_value)
        return True
    except ValueError:
        return False


def _is_valid_time(time_value: str) -> bool:
    """Return whether a time value is valid HH:MM."""
    import re

    return re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time_value) is not None


def _is_valid_zip_code(zip_code: str) -> bool:
    """Return whether a ZIP code uses US 5-digit or ZIP+4 format."""
    return re.fullmatch(r"\d{5}(?:-\d{4})?", zip_code) is not None


def _is_valid_positive_dimension(dimension_value: str) -> bool:
    """Return whether an inch dimension is a positive numeric value."""
    try:
        numeric_value = float(dimension_value)
    except ValueError:
        return False
    return numeric_value >= 0.0


def _is_valid_numeric_reading(reading: str) -> bool:
    """Return whether a water chemistry reading is numeric."""
    try:
        numeric_value = float(reading)
        return math.isfinite(numeric_value)
    except ValueError:
        return False


def _is_valid_service_price(price: str) -> bool:
    """Return whether a SKU price is a finite, non-negative number."""
    try:
        numeric_price = float(price)
    except (TypeError, ValueError):
        return False
    return math.isfinite(numeric_price) and numeric_price >= 0.0


def _is_valid_ph_value(ph_value: str) -> bool:
    """Return whether a pH value is numeric and within 0.0 through 14.0."""
    try:
        numeric_value = float(ph_value)
    except ValueError:
        return False
    return 0.0 <= numeric_value <= 14.0


def _is_checked(value: object) -> bool:
    """Return whether a checkbox value is true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return False


def _checkbox_value(form: dict[str, list[str]], name: str) -> bool:
    """Return whether a submitted checkbox is checked."""
    value = _first(form, name).strip().lower()
    return value in ("true", "1", "yes", "on")


def _text_area(name: str, label: str, value: str) -> str:
    """Render a labeled text area."""
    return (
        f"<label>{html.escape(label)}"
        f"<textarea name=\"{html.escape(name)}\" rows=\"5\" "
        f"maxlength=\"{NOTE_MAX_LENGTH}\" "
        'aria-describedby="validation-instructions">'
        f"{html.escape(value)}</textarea></label>"
    )


def _simple_checkbox_field(
    name: str,
    label: str,
    checked: bool,
) -> str:
    """Render a standalone checkbox input."""
    checked_attribute = " checked" if checked else ""
    return (
        "<label class=\"checkbox-label\">"
        f"<input type=\"checkbox\" name=\"{html.escape(name)}\" "
        f"value=\"{html.escape(label)}\"{checked_attribute}>"
        f"{html.escape(label)}</label>"
    )


def _checkbox_field(
    name: str,
    label: str,
    checked: bool,
    note_name: str,
    note_value: str,
    note_label: str,
) -> str:
    """Render a checkbox and its short-note field."""
    checked_attribute = " checked" if checked else ""
    hidden_attribute = "" if checked else " hidden"
    return (
        "<div class=\"checkbox-field\">"
        f"<label class=\"checkbox-label\"><input type=\"checkbox\" name=\"{html.escape(name)}\""
        f"{checked_attribute} data-toggle-note=\"{html.escape(note_name)}\">"
        f"{html.escape(label)}</label>"
        f"<label class=\"short-note\" data-note=\"{html.escape(note_name)}\"{hidden_attribute}>"
        f"{html.escape(note_label)}"
        f"<input type=\"text\" name=\"{html.escape(note_name)}\" "
        f"value=\"{html.escape(note_value)}\" maxlength=\"120\"></label>"
        "</div>"
    )


def _delete_button(base_path: str, record_id: Optional[str]) -> str:
    """Render a delete form button when editing an existing record."""
    if not record_id:
        return ""
    return (
        "<button type=\"submit\" formmethod=\"post\" "
        f"formaction=\"{html.escape(base_path)}/{html.escape(record_id)}/delete\" "
        "class=\"danger\">Delete</button>"
    )


def make_server(application: SpaManagerApplication) -> ThreadingHTTPServer:
    """Build a configured HTTP server."""
    SpaManagerHandler.application = application
    return ThreadingHTTPServer(
        (application.settings.host, application.settings.port),
        SpaManagerHandler,
    )
