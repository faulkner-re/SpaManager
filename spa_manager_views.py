#!/usr/bin/env python3
"""View and domain orchestration helpers for the SpaManager Flask app."""

from __future__ import annotations

import configparser
import json
import logging
import math
import re
import secrets
import threading
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlencode

from flask import Response, abort, make_response, render_template, request
from config import APP_ROOT, ApplicationSettings
from spa_manager_security import (
    MANAGER,
    PASSWORD_MIN_LENGTH,
    UNUSABLE_PASSWORD_HASH,
    USER,
    LoginThrottle,
    SessionStore,
    hash_password,
    is_loopback,
    verify_password,
)
from spa_manager_storage import (
    COVERED_EQUIPMENT_TYPES,
    DEFAULT_EQUIPMENT_TYPE,
    EQUIPMENT_TYPES,
    DataValidationError,
    SqliteRepository,
)

APP_ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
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
VISIT_STATUSES = (
    "Scheduled",
    "In progress",
    "Completed",
    "Cancelled",
)
US_STATES = (
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
)

ROLE_LABELS = {MANAGER: "Manager", USER: "User"}
# Serializes user changes so two request threads cannot both pass a check
# (duplicate username, acting user is still a manager) and then both write.
USER_WRITE_LOCK = threading.Lock()

class SpaManagerApplication:
    """Hold application dependencies for Flask views."""

    def __init__(
        self,
        settings: ApplicationSettings,
        repository: SqliteRepository,
        session_store: SessionStore,
        service_prices: dict[str, str],
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.session_store = session_store
        self.service_prices = service_prices
        self.login_throttle = LoginThrottle()

READING_FIELDS = (
    "ph_value",
    "free_chlorine",
    "total_chlorine",
    "total_alkalinity",
    "water_temperature",
    "calcium_hardness",
)
NOTICE_MESSAGES = {
    "saved": "Record saved.",
    "saved-next": "Record saved. The next visit is scheduled.",
    "deleted": "Record deleted.",
    "backups-on": "Daily backups are on.",
    "backups-off": "Daily backups are off.",
}

class SpaManagerViews:
    """Render SpaManager pages and process Flask-backed form submissions."""

    application: SpaManagerApplication
    response: Response | None

    def __init__(self, application: SpaManagerApplication) -> None:
        """Initialize a view service for the current Flask request."""
        self.application = application
        self.response = None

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
        if path == "/setup" and self._refuse_remote_setup():
            return
        template_name = "setup.html" if path == "/setup" else "login.html"
        self._send_template(HTTPStatus.OK, template_name)

    def _setup(self, form: dict[str, list[str]]) -> None:
        """Create the first local administrator."""
        username = _first(form, "username").strip()
        password = _first(form, "password")
        with USER_WRITE_LOCK:
            if self.application.repository.has_users():
                self._send_template(HTTPStatus.CONFLICT, "setup_complete.html")
                return
            if self._refuse_remote_setup():
                return
            error = _username_error(username) or _password_error(
                password,
                _first(form, "confirmation"),
            )
            if error:
                self._send_error_page(error)
                return
            self.application.repository.create_record(
                "users",
                {
                    "username": username,
                    "password_hash": hash_password(password),
                    "role": MANAGER,
                },
            )
        self._login(form)

    def _refuse_remote_setup(self) -> bool:
        """Send an error and return True unless the visitor is on this host.

        Whoever completes setup owns the application, so it must not be open to
        the internet, even if the data directory is ever lost or empty. An SSH
        tunnel arrives from loopback; visitors through Caddy do not.
        """
        if is_loopback(request.remote_addr or ""):
            return False
        self._send_error_page(
            "Setup is only available through an SSH tunnel to the server. "
            "See the README.",
            HTTPStatus.FORBIDDEN,
        )
        return True

    def _login(self, form: dict[str, list[str]]) -> None:
        """Authenticate a user and create a browser session."""
        username = _first(form, "username").strip()
        password = _first(form, "password")
        client = request.remote_addr or ""
        if not self.application.login_throttle.allow(client):
            LOGGER.warning("Login refused, too many attempts: client=%s", client)
            self._send_error_page(
                "Too many failed login attempts. Try again in 15 minutes.",
                HTTPStatus.TOO_MANY_REQUESTS,
            )
            return
        user = self.application.repository.find_user(username)
        encoded_hash = UNUSABLE_PASSWORD_HASH
        if user is not None:
            encoded_hash = str(user.get("password_hash", ""))
        if not verify_password(password, encoded_hash):
            # Never log the username: people type passwords into that field.
            LOGGER.warning("Login failed: client=%s", client)
            self._send_error_page("Invalid username or password.")
            return
        self.application.login_throttle.clear(client)
        token, _ = self.application.session_store.create(username)
        response = make_response("", HTTPStatus.SEE_OTHER)
        response.set_cookie(
            "spa_manager_session",
            token,
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
            path="/",
        )
        response.headers["Location"] = "/dashboard"
        self.response = response

    def _logout(self) -> None:
        """Delete the current browser session."""
        token = self._session_token()
        self.application.session_store.delete(token)
        response = make_response("", HTTPStatus.SEE_OTHER)
        response.delete_cookie(
            "spa_manager_session",
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
            path="/",
        )
        response.headers["Location"] = "/login"
        self.response = response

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
        self._send_template(
            HTTPStatus.OK,
            "dashboard.html",
            username=username,
            customer_count=len(self.application.repository.list_records("customers")),
            property_count=len(self.application.repository.list_records("properties")),
            hot_tub_count=len(self.application.repository.list_records("hot_tubs")),
            visit_count=len(visits),
            today_visits=today_visits,
            upcoming_visits=upcoming_visits[:10],
            service_prices=sorted(self.application.service_prices.items()),
        )

    def _serve_settings(self) -> None:
        """Serve the backup toggle and all values from config.ini and sku.ini."""
        parser = configparser.ConfigParser()
        parser.read(APP_ROOT / "config.ini", encoding="utf-8")
        config_sections = [
            {"name": section_name, "rows": parser.items(section_name)}
            for section_name in parser.sections()
        ]
        self._send_template(
            HTTPStatus.OK,
            "settings.html",
            csrf_token=self._csrf_token(),
            backups_enabled=self.application.repository.backups_enabled(),
            config_sections=config_sections,
            sku_prices=sorted(self.application.service_prices.items()),
        )

    def _save_backup_setting(self, form: dict[str, list[str]]) -> None:
        """Turn the daily backup job on or off."""
        choice = _first(form, "backups")
        if choice not in ("on", "off"):
            self._send_error_page("Choose whether daily backups are on or off.")
            return
        try:
            self.application.repository.set_backups_enabled(choice == "on")
        except OSError:
            self._send_error_page(
                "The backup setting could not be saved.",
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._redirect(_with_notice("/settings", f"backups-{choice}"))

    def _serve_user_list(self) -> None:
        """Serve the user list."""
        actor = self._require_manager()
        users = [
            {
                **_user_summary(user),
                "is_self": user["id"] == actor["id"],
            }
            for user in self.application.repository.list_records("users")
        ]
        users.sort(key=lambda user: str(user["username"]).casefold())
        self._send_template(HTTPStatus.OK, "users/list.html", users=users)

    def _serve_user_form(self, record_id: Optional[str]) -> None:
        """Serve the create or edit user form."""
        actor = self._require_manager()
        user = None
        if record_id:
            user = self._find_user_by_id(record_id)
            if user is None:
                self._send_error_page("User not found.", HTTPStatus.NOT_FOUND)
                return
        role = str(user.get("role", "")) if user else USER
        self._send_template(
            HTTPStatus.OK,
            "users/form.html",
            heading="Edit user" if user else "Add user",
            csrf_token=self._csrf_token(),
            user=_user_summary(user) if user else None,
            is_self=bool(user) and user["id"] == actor["id"],
            # A bad or missing stored role falls back to the least privileged one.
            role=role if role in ROLE_LABELS else USER,
            role_options=list(ROLE_LABELS.items()),
        )

    def _save_user(self, form: dict[str, list[str]]) -> None:
        """Create a user, or change a user's role and password."""
        record_id = _first(form, "id").strip()
        with USER_WRITE_LOCK:
            actor = self._require_manager()
            if record_id:
                self._update_user(actor, record_id, form)
            else:
                self._create_user(form)

    def _create_user(self, form: dict[str, list[str]]) -> None:
        """Create a user. The caller holds USER_WRITE_LOCK."""
        username = _first(form, "username").strip()
        password = _first(form, "password")
        error = _username_error(username) or _password_error(
            password,
            _first(form, "confirmation"),
        )
        if error:
            self._send_error_page(error)
            return
        taken = {
            str(user.get("username", "")).casefold()
            for user in self.application.repository.list_records("users")
        }
        if username.casefold() in taken:
            self._send_error_page("That username is already taken.")
            return
        try:
            self.application.repository.create_record(
                "users",
                {
                    "username": username,
                    "password_hash": hash_password(password),
                    "role": _first(form, "role"),
                },
            )
        except DataValidationError as error:
            self._send_error_page(str(error))
            return
        self._redirect(_with_notice("/users", "saved"))

    def _update_user(
        self,
        actor: dict[str, object],
        record_id: str,
        form: dict[str, list[str]],
    ) -> None:
        """Apply a role change or password reset. The caller holds USER_WRITE_LOCK."""
        user = self._find_user_by_id(record_id)
        if user is None:
            self._send_error_page("User not found.", HTTPStatus.NOT_FOUND)
            return
        role = _first(form, "role")
        changes: dict[str, object] = {}
        if user["id"] != actor["id"]:
            changes["role"] = role
        elif role and role != actor["role"]:
            self._send_error_page("You cannot change your own role.")
            return
        password = _first(form, "password")
        confirmation = _first(form, "confirmation")
        if password or confirmation:
            error = _password_error(password, confirmation)
            if error:
                self._send_error_page(error)
                return
            changes["password_hash"] = hash_password(password)
        try:
            self.application.repository.update_record("users", record_id, changes)
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        if "password_hash" in changes:
            self.application.session_store.delete_for_user(str(user["username"]))
        self._redirect(_with_notice("/users", "saved"))

    def _delete_user(self, record_id: str, form: dict[str, list[str]]) -> None:
        """Delete another user after confirmation and end their sessions."""
        with USER_WRITE_LOCK:
            actor = self._require_manager()
            user = self._find_user_by_id(record_id)
            if user is None:
                self._send_error_page("User not found.", HTTPStatus.NOT_FOUND)
                return
            if user["id"] == actor["id"]:
                self._send_error_page("You cannot delete your own account.")
                return
            self._delete_record(
                "users",
                record_id,
                "/users",
                form,
                "user",
                cancel_path=f"/users/{record_id}/edit",
            )
            if self._find_user_by_id(record_id) is None:
                self.application.session_store.delete_for_user(str(user["username"]))

    def _find_user_by_id(self, record_id: str) -> Optional[dict[str, object]]:
        """Find a user by exact record ID.

        A file lookup by ID would ignore case on some filesystems, which would
        let a re-cased ID slip past the self-protection checks.
        """
        for user in self.application.repository.list_records("users"):
            if user["id"] == record_id:
                return user
        return None

    def _current_user(self) -> Optional[dict[str, object]]:
        """Return the user record behind the live session."""
        username = self._authenticated_username()
        if username is None:
            return None
        return self.application.repository.find_user(username)

    def _require_manager(self) -> dict[str, object]:
        """Return the acting user, aborting with 403 unless still a manager."""
        user = self._current_user()
        if user is None or user.get("role") != MANAGER:
            abort(403)
        return user

    def _serve_customer_list(self) -> None:
        """Serve the customer list."""
        customers = [
            {
                "id": str(customer["id"]),
                "name": _customer_display_name(customer),
                "phone": str(customer.get("phone", "")),
                "status": str(customer.get("lead_status", "")),
            }
            for customer in self.application.repository.list_records("customers")
        ]
        self._send_template(HTTPStatus.OK, "customers/list.html", customers=customers)

    def _serve_customer_detail(self, record_id: str) -> None:
        """Serve a read-only customer detail page."""
        record = self.application.repository.get_record("customers", record_id)
        if record is None:
            self._send_error_page("Customer not found.", HTTPStatus.NOT_FOUND)
            return
        properties = [
            {"id": str(prop["id"]), "label": _property_display_address(prop)}
            for prop in self.application.repository.list_records("properties")
            if str(prop.get("customer_id")) == record_id
        ]
        fields = (
            ("Name", _customer_display_name(record)),
            ("Phone", str(record.get("phone", ""))),
            ("Email", str(record.get("email", ""))),
            ("Preferred Contact Method", str(record.get("preferred_contact_method", ""))),
            ("Lead Status", str(record.get("lead_status", ""))),
            ("Referral Source", str(record.get("referral_source", ""))),
            ("Billing Preference", str(record.get("billing_preference", ""))),
            ("Start Date", str(record.get("start_date", ""))),
            ("Notes", str(record.get("notes", ""))),
        )
        self._send_template(
            HTTPStatus.OK,
            "customers/detail.html",
            record_id=record_id,
            fields=fields,
            properties=properties,
        )

    def _serve_customer_form(self, record_id: Optional[str]) -> None:
        """Serve create or edit customer form."""
        record = self.application.repository.get_record("customers", record_id) if record_id else {}
        if record_id and record is None:
            self._send_error_page("Customer not found.", HTTPStatus.NOT_FOUND)
            return
        record = record or {}
        self._send_template(
            HTTPStatus.OK,
            "customers/form.html",
            heading="Edit customer" if record_id else "Add customer",
            csrf_token=self._csrf_token(),
            record_id=str(record.get("id", "")),
            values={
                "first_name": str(record.get("first_name", "")),
                "last_name": str(record.get("last_name", "")),
                "phone": str(record.get("phone", "")),
                "email": str(record.get("email", "")),
                "start_date": str(record.get("start_date", "")),
                "notes": str(record.get("notes", "")),
            },
            preferred_contact_method=str(record.get("preferred_contact_method", "Text") or "Text"),
            preferred_contact_options=_option_pairs(PREFERRED_CONTACT_METHODS),
            lead_status=str(record.get("lead_status", "")),
            lead_status_options=_option_pairs(LEAD_STATUSES),
            referral_source=str(record.get("referral_source", "")),
            referral_options=_option_pairs(REFERRAL_SOURCES),
            billing_preference=str(record.get("billing_preference", "")),
            billing_options=_option_pairs(BILLING_PREFERENCES),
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
        rows = [
            {
                "id": str(prop["id"]),
                "name": _property_display_name(prop),
                "visit_frequency": str(prop.get("visit_frequency", "")),
                "parking": str(prop.get("parking", "")),
            }
            for prop in properties
        ]
        new_link = "/properties/new"
        if customer_id:
            new_link += f"?{urlencode({'customer_id': customer_id})}"
        self._send_template(
            HTTPStatus.OK,
            "properties/list.html",
            rows=rows,
            new_link=new_link,
        )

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
            {"id": str(tub["id"]), "label": _equipment_label(tub)}
            for tub in self.application.repository.list_records("hot_tubs")
            if str(tub.get("property_id")) == record_id
        ]
        fields = [
            ("Customer", customer_name),
            ("Site Nickname", str(record.get("site_nickname", ""))),
            ("Visit Frequency", str(record.get("visit_frequency", ""))),
            ("Street Address", str(record.get("street_address", ""))),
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
        self._send_template(
            HTTPStatus.OK,
            "properties/detail.html",
            record_id=record_id,
            fields=tuple(fields),
            hot_tubs=hot_tubs,
        )
        self._forbid_browser_storage()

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
        self._send_template(
            HTTPStatus.OK,
            "properties/form.html",
            heading="Edit property" if record_id else "Add property",
            csrf_token=self._csrf_token(),
            record_id=str(record.get("id", "")),
            customers=[
                {"id": str(customer["id"]), "name": _customer_display_name(customer)}
                for customer in customers
            ],
            default_customer=str(record.get("customer_id") or _query_first(query, "customer_id") or ""),
            values={
                "site_nickname": str(record.get("site_nickname", "")),
                "street_address": str(record.get("street_address", "")),
                "street_address_2": str(record.get("street_address_2", "")),
                "city": str(record.get("city", "")),
                "zip_code": str(record.get("zip_code", "")),
                "access_code": str(record.get("access_code", "")),
                "parking": str(record.get("parking", "")),
                "notes": str(record.get("notes", "")),
                "pets_note": str(record.get("pets_note", "")),
                "water_access_note": str(record.get("water_access_note", "")),
                "power_access_note": str(record.get("power_access_note", "")),
            },
            state=str(record.get("state", "WA") or "WA"),
            state_options=_option_pairs(US_STATES),
            visit_frequency=str(record.get("visit_frequency", "")),
            visit_frequency_options=_option_pairs(VISIT_FREQUENCIES),
            pets=_is_checked(record.get("pets")),
            water_access=_is_checked(record.get("water_access")),
            power_access=_is_checked(record.get("power_access")),
        )
        if record_id:
            self._forbid_browser_storage()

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
        rows = [
            {
                "id": str(tub["id"]),
                "name": _hot_tub_display_name(tub),
                "equipment_type": _equipment_type(tub),
                "model": str(tub.get("model", "")),
                "visit_frequency": properties.get(str(tub.get("property_id")), ""),
            }
            for tub in hot_tubs
        ]
        new_link = "/hot-tubs/new"
        if property_id:
            new_link += f"?{urlencode({'property_id': property_id})}"
        self._send_template(
            HTTPStatus.OK,
            "hot_tubs/list.html",
            rows=rows,
            new_link=new_link,
        )

    def _serve_hot_tub_detail(self, record_id: str) -> None:
        """Serve a read-only hot-tub detail page."""
        record = self.application.repository.get_record("hot_tubs", record_id)
        if record is None:
            self._send_error_page("Equipment not found.", HTTPStatus.NOT_FOUND)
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
        equipment_type = _equipment_type(record)
        fields = [
            ("Property", property_name),
            ("Customer", customer_name),
            ("Type", equipment_type),
            ("Nickname", str(record.get("tub_nickname", ""))),
            ("Make", str(record.get("make", ""))),
            ("Model", str(record.get("model", ""))),
            ("Serial Number", str(record.get("serial_number", ""))),
            ("Year", str(record.get("year", ""))),
            ("Gallons", str(record.get("gallons", ""))),
            ("Primary Sanitizer", str(record.get("primary_sanitizer_type", record.get("sanitizer_type", "")))),
            ("Secondary Sanitizers", ", ".join(str(value) for value in secondary_sanitizers)),
        ]
        if equipment_type in COVERED_EQUIPMENT_TYPES:
            fields.append(
                (
                    "Cover Measurements",
                    "Width: "
                    f"{record.get('cover_width_inches', '')} inches; "
                    "Height: "
                    f"{record.get('cover_height_inches', '')} inches; "
                    "Depth: "
                    f"{record.get('cover_depth_inches', '')} inches",
                )
            )
        fields.extend(
            [
                ("Warranty Details", str(record.get("warranty_details", ""))),
                ("Notes", str(record.get("notes", ""))),
            ]
        )
        self._send_template(
            HTTPStatus.OK,
            "hot_tubs/detail.html",
            record_id=record_id,
            property_id=property_id,
            equipment_type=equipment_type,
            fields=tuple(fields),
        )

    def _serve_hot_tub_form(
        self,
        record_id: Optional[str],
        query: dict[str, list[str]],
    ) -> None:
        """Serve create or edit hot-tub form."""
        record = self.application.repository.get_record("hot_tubs", record_id) if record_id else {}
        if record_id and record is None:
            self._send_error_page("Equipment not found.", HTTPStatus.NOT_FOUND)
            return
        record = record or {}
        properties = self.application.repository.list_records("properties")
        if not properties:
            self._send_error_page("Add a property before adding equipment.")
            return
        default_property = str(record.get("property_id") or _query_first(query, "property_id") or "")
        if not default_property and properties:
            default_property = str(properties[0].get("id", ""))
        selected_property = next(
            (prop for prop in properties if str(prop.get("id")) == default_property),
            None,
        )
        selected_customer = None
        if selected_property is not None:
            selected_customer = self.application.repository.get_record(
                "customers",
                str(selected_property.get("customer_id", "")),
            )
        secondary_sanitizers = record.get("secondary_sanitizers", [])
        if not isinstance(secondary_sanitizers, list):
            secondary_sanitizers = []
        repository = self.application.repository
        self._send_template(
            HTTPStatus.OK,
            "hot_tubs/form.html",
            heading="Edit equipment" if record_id else "Add equipment",
            csrf_token=self._csrf_token(),
            record_id=str(record.get("id", "")),
            customer_context=_customer_context(selected_customer),
            property_options=[
                {
                    "id": str(prop["id"]),
                    "label": _property_display_address(prop),
                    "selected": str(prop["id"]) == default_property,
                    "customer_name": _property_customer_name(repository, prop),
                    "customer_phone": _property_customer_field(repository, prop, "phone"),
                    "customer_email": _property_customer_field(repository, prop, "email"),
                    "customer_preferred": _property_customer_field(repository, prop, "preferred_contact_method"),
                    "customer_lead_status": _property_customer_field(repository, prop, "lead_status"),
                    "customer_billing": _property_customer_field(repository, prop, "billing_preference"),
                }
                for prop in properties
            ],
            values={
                "tub_nickname": str(record.get("tub_nickname", "")),
                "make": str(record.get("make", "")),
                "model": str(record.get("model", "")),
                "serial_number": str(record.get("serial_number", "")),
                "year": str(record.get("year", "")),
                "gallons": str(record.get("gallons", "")),
                "cover_width_inches": str(record.get("cover_width_inches", "")),
                "cover_height_inches": str(record.get("cover_height_inches", "")),
                "cover_depth_inches": str(record.get("cover_depth_inches", "")),
                "warranty_details": str(record.get("warranty_details", "")),
                "notes": str(record.get("notes", "")),
            },
            equipment_type=_equipment_type(record),
            equipment_type_options=_option_pairs(EQUIPMENT_TYPES),
            covered_equipment_types=COVERED_EQUIPMENT_TYPES,
            primary_sanitizer=str(record.get("primary_sanitizer_type", "") or ""),
            primary_sanitizer_options=_option_pairs(PRIMARY_SANITIZER_TYPES),
            secondary_sanitizers=[
                (option, option in secondary_sanitizers)
                for option in SECONDARY_SANITIZER_TYPES
            ],
        )

    def _save_hot_tub(self, form: dict[str, list[str]]) -> None:
        """Create or update an equipment record."""
        equipment_type = _first(form, "equipment_type").strip() or DEFAULT_EQUIPMENT_TYPE
        if equipment_type not in EQUIPMENT_TYPES:
            self._send_error_page("Select a valid equipment type.")
            return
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
            "equipment_type": equipment_type,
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
        """Serve visit history, optionally filtered by equipment or to one's own."""
        hot_tub_id = _query_first(query, "hot_tub_id")
        only_mine = _query_first(query, "assigned") == "me"
        visits = self.application.repository.list_records("visits")
        if hot_tub_id:
            visits = [visit for visit in visits if str(visit.get("hot_tub_id")) == hot_tub_id]
        if only_mine:
            username = self._authenticated_username()
            visits = [visit for visit in visits if visit.get("assigned_to") == username]
        visits.sort(
            key=lambda visit: (str(visit.get("date", "")), str(visit.get("time", ""))),
            reverse=True,
        )
        rows = [
            {
                "id": str(visit["id"]),
                "date": str(visit.get("date", "")),
                "time": str(visit.get("time", "")),
                "status": str(visit.get("status", "")),
                "assigned_to": str(visit.get("assigned_to") or "") or "Unassigned",
            }
            for visit in visits
        ]
        equipment_query = {"hot_tub_id": hot_tub_id} if hot_tub_id else {}
        new_link = "/visits/new"
        all_link = "/visits"
        if equipment_query:
            new_link += f"?{urlencode(equipment_query)}"
            all_link += f"?{urlencode(equipment_query)}"
        self._send_template(
            HTTPStatus.OK,
            "visits/list.html",
            rows=rows,
            only_mine=only_mine,
            all_link=all_link,
            mine_link=f"/visits?{urlencode({**equipment_query, 'assigned': 'me'})}",
            new_link=new_link,
        )

    def _serve_visit_detail(self, record_id: str) -> None:
        """Serve a read-only visit detail page."""
        record = self.application.repository.get_record("visits", record_id)
        if record is None:
            self._send_error_page("Visit not found.", HTTPStatus.NOT_FOUND)
            return
        hot_tub_id = str(record.get("hot_tub_id", ""))
        hot_tub = self.application.repository.get_record("hot_tubs", hot_tub_id)
        hot_tub_name = _equipment_label(hot_tub) if hot_tub else "Not set"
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
            ("Assigned To", str(record.get("assigned_to") or "") or "Unassigned"),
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
            ("Equipment", hot_tub_name),
        )
        self._send_template(
            HTTPStatus.OK,
            "visits/detail.html",
            record_id=record_id,
            fields=fields,
            hot_tub_id=hot_tub_id,
            property_id=str(record.get("property_id", "")),
            customer_id=str(record.get("customer_id", "")),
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
            self._send_error_page("Add a property and equipment before adding a visit.")
            return
        default_hot_tub = str(record.get("hot_tub_id") or _query_first(query, "hot_tub_id") or "")
        if not record_id and default_hot_tub:
            previous_visit = self._previous_visit(default_hot_tub)
            if previous_visit:
                record = {
                    "hot_tub_id": default_hot_tub,
                    "date": _today_string(),
                    "time": _now_time_string(),
                    "status": "Scheduled",
                    "assigned_to": previous_visit.get("assigned_to", ""),
                    "service_sku": previous_visit.get("service_sku", ""),
                    "ph_value": previous_visit.get("ph_value", ""),
                    "free_chlorine": previous_visit.get("free_chlorine", ""),
                    "total_chlorine": previous_visit.get("total_chlorine", ""),
                    "total_alkalinity": previous_visit.get("total_alkalinity", ""),
                    "water_temperature": previous_visit.get("water_temperature", ""),
                    "calcium_hardness": previous_visit.get("calcium_hardness", ""),
                    "work_notes": "",
                }
        assigned_to = str(record.get("assigned_to") or "")
        assignee_options = [
            (username, username)
            for username in self.application.repository.list_usernames()
        ]
        if record_id and assigned_to and (assigned_to, assigned_to) not in assignee_options:
            # A finished visit keeps a deleted user's name unless someone changes it.
            assignee_options.append((assigned_to, f"{assigned_to} (deleted user)"))
        self._send_template(
            HTTPStatus.OK,
            "visits/form.html",
            heading="Edit visit" if record_id else "Add visit",
            csrf_token=self._csrf_token(),
            record_id=str(record.get("id", "")),
            hot_tub_options=[
                (str(tub["id"]), _equipment_label(tub))
                for tub in hot_tubs
            ],
            default_hot_tub=default_hot_tub,
            date=str(record.get("date", _today_string())),
            time=str(record.get("time", _now_time_string())),
            visit_status=str(record.get("status", "Scheduled")),
            status_options=_option_pairs(VISIT_STATUSES),
            assigned_to=assigned_to,
            assignee_options=assignee_options,
            selected_service_sku=str(record.get("service_sku", "")).strip(),
            service_options=[
                (sku, f"{sku.replace('_', ' ').title()} - ${float(price):,.2f}")
                for sku, price in sorted(self.application.service_prices.items())
                if _is_valid_service_price(price)
            ],
            values={
                "ph_value": str(record.get("ph_value", "")),
                "free_chlorine": str(record.get("free_chlorine", "")),
                "total_chlorine": str(record.get("total_chlorine", "")),
                "total_alkalinity": str(record.get("total_alkalinity", "")),
                "water_temperature": str(record.get("water_temperature", "")),
                "calcium_hardness": str(record.get("calcium_hardness", "")),
                "work_notes": str(record.get("work_notes", "")),
            },
        )

    def _save_visit(self, form: dict[str, list[str]]) -> None:
        """Create or update a timestamped visit without overwriting history."""
        hot_tub_id = _first(form, "hot_tub_id").strip()
        hot_tub = self.application.repository.get_record("hot_tubs", hot_tub_id)
        if hot_tub is None:
            self._send_error_page("Equipment not found.")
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
        visit_status = _first(form, "status").strip() or "Scheduled"
        if visit_status not in VISIT_STATUSES:
            self._send_error_page("Select a valid visit status.")
            return
        fields = {
            "hot_tub_id": hot_tub_id,
            "property_id": property_id,
            "customer_id": customer_id,
            "date": date_value,
            "time": time_value,
            "status": visit_status,
            "service_sku": service_sku,
            "billable_value": billable_value,
            "ph_value": ph_value,
            **chemistry_fields,
            "work_notes": _first(form, "work_notes").strip(),
            "timestamp": _utc_timestamp(),
        }
        if "assigned_to" in form:
            fields["assigned_to"] = _first(form, "assigned_to").strip()
        record_id = _first(form, "id").strip()
        try:
            next_visit_created = self.application.repository.save_visit(
                record_id, fields, _today_string()
            )
        except (DataValidationError, KeyError) as error:
            self._send_error_page(str(error))
            return
        notice = "saved-next" if next_visit_created else "saved"
        self._redirect(_with_notice(f"/visits?hot_tub_id={hot_tub_id}", notice))

    def _previous_visit(self, hot_tub_id: str) -> Optional[dict[str, object]]:
        """Return the newest prior visit for prefill, never as an update target.

        Scheduled visits without readings are skipped: they have nothing to copy,
        and the one created for a completed visit is always the newest.
        """
        visits = [
            visit
            for visit in self.application.repository.list_records("visits")
            if str(visit.get("hot_tub_id")) == hot_tub_id
            and (
                str(visit.get("status", "")) != "Scheduled"
                or any(visit.get(reading) for reading in READING_FIELDS)
            )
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
        cancel_path: str = "",
    ) -> None:
        """Delete a record after explicit confirmation, protecting child relationships."""
        if _first(form, "confirm_delete") != "yes":
            self._serve_delete_confirmation(
                record_id,
                redirect_path,
                entity_label,
                cancel_path or f"{redirect_path}/{record_id}",
            )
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
        cancel_path: str,
    ) -> None:
        """Ask the user to confirm a destructive delete before submitting it."""
        if self._session() is None:
            self._redirect("/login")
            return
        self._send_template(
            HTTPStatus.OK,
            "delete_confirm.html",
            entity_label=entity_label,
            record_id=record_id,
            redirect_path=redirect_path,
            cancel_path=cancel_path,
            csrf_token=self._csrf_token(),
        )

    def _authenticated_username(self) -> Optional[str]:
        """Return the username for a live session."""
        token = self._session_token()
        session = self.application.session_store.get(token)
        if session is None:
            return None
        return session.username

    def _session_token(self) -> str:
        """Return the session token from the request cookie."""
        return request.cookies.get("spa_manager_session", "")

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
            # Bytes, because compare_digest raises on non-ASCII text.
            submitted_token.encode("utf-8"),
            getattr(session, "csrf_token").encode("utf-8"),
        )

    def _send_error_page(
        self,
        message: str,
        status: HTTPStatus = HTTPStatus.BAD_REQUEST,
    ) -> None:
        """Send a validated, escaped error page."""
        self._send_template(status, "error.html", message=message)

    def _send_json(self, payload: dict[str, object]) -> None:
        """Send a JSON response."""
        self.response = make_response(
            json.dumps(payload),
            HTTPStatus.OK,
        )
        self.response.headers["Content-Type"] = "application/json"


    def _send_template(
        self,
        status: HTTPStatus | int,
        template_name: str,
        **context: object,
    ) -> None:
        """Render a Jinja template with Flask and send it as the HTML response.

        Args:
            status: HTTP status code for the response.
            template_name: Template path relative to the templates directory.
            **context: Plain data passed to the template. Jinja escapes it.
        """
        context.setdefault("notice", _notice_message())
        # Only hides controls; protect_route is what enforces the role.
        user = self._current_user()
        context["is_manager"] = user is not None and user.get("role") == MANAGER
        response = make_response(render_template(template_name, **context), status)
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        self.response = response

    def _forbid_browser_storage(self) -> None:
        """Keep a page that shows a gate or lockbox code out of browser caches."""
        if self.response is not None:
            self.response.headers["Cache-Control"] = "no-store"

    def _csrf_token(self) -> str:
        """Return the CSRF token for the live session, or an empty string."""
        session = self._session()
        if session is None:
            return ""
        return str(getattr(session, "csrf_token", ""))

    def _redirect(self, location: str) -> None:
        """Send a safe see-other redirect."""
        response = make_response("", HTTPStatus.SEE_OTHER)
        response.headers["Location"] = location
        self.response = response





def _notice_message() -> Optional[str]:
    """Return the whitelisted success notice named by the query string, if any."""
    return NOTICE_MESSAGES.get(request.args.get("notice", ""))

def _username_error(username: str) -> str:
    """Return why a new username is unacceptable, or an empty string."""
    if len(username) < 3:
        return "Username must contain at least 3 characters."
    return ""

def _password_error(password: str, confirmation: str) -> str:
    """Return why a new password is unacceptable, or an empty string."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must contain at least {PASSWORD_MIN_LENGTH} characters."
    if password != confirmation:
        return "Passwords do not match."
    return ""

def _user_summary(user: dict[str, object]) -> dict[str, str]:
    """Return the only user fields templates may see."""
    return {
        "id": str(user["id"]),
        "username": str(user.get("username", "")),
        "role_label": ROLE_LABELS.get(str(user.get("role", "")), "Not set"),
    }

def _option_pairs(values: tuple[str, ...]) -> list[tuple[str, str]]:
    """Return (value, label) pairs where the label is the value itself."""
    return [(value, value) for value in values]

def _with_notice(location: str, notice: str) -> str:
    """Append a whitelisted notice key to a redirect location."""
    separator = "&" if "?" in location else "?"
    return f"{location}{separator}{urlencode({'notice': notice})}"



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












def _customer_display_name(customer: dict[str, object]) -> str:
    """Return a customer display name."""
    first_name = str(customer.get("first_name", "")).strip()
    last_name = str(customer.get("last_name", "")).strip()
    if first_name or last_name:
        return f"{first_name} {last_name}".strip()
    return str(customer.get("name", "")).strip()

def _property_customer_name(
    repository: SqliteRepository,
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
    repository: SqliteRepository,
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

def _customer_context(customer: dict[str, object] | None) -> dict[str, str]:
    """Return display values for the read-only customer card on hot-tub forms."""
    if customer is None:
        return {
            key: "Not set"
            for key in ("name", "phone", "email", "preferred", "lead_status", "billing")
        }
    return {
        "name": _customer_display_name(customer) or "Not set",
        "phone": str(customer.get("phone", "")).strip() or "Not set",
        "email": str(customer.get("email", "")).strip() or "Not set",
        "preferred": str(customer.get("preferred_contact_method") or "").strip() or "Not set",
        "lead_status": str(customer.get("lead_status") or "").strip() or "Not set",
        "billing": str(customer.get("billing_preference", "")).strip() or "Not set",
    }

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
        address = ""
    if site_nickname:
        return f"{site_nickname} — {address}" if address else site_nickname
    return address

def _property_display_name(prop: dict[str, object]) -> str:
    """Return a property nickname or address fallback."""
    site_nickname = str(prop.get("site_nickname", "")).strip()
    if site_nickname:
        return site_nickname
    return _property_display_address(prop)

def _equipment_type(tub: dict[str, object]) -> str:
    """Return the equipment type, which older records do not have."""
    return str(tub.get("equipment_type") or DEFAULT_EQUIPMENT_TYPE)

def _equipment_label(tub: dict[str, object]) -> str:
    """Return the display name followed by the type, for links and selectors."""
    name = _hot_tub_display_name(tub)
    equipment_type = _equipment_type(tub)
    return name if name == equipment_type else f"{name} ({equipment_type})"

def _hot_tub_display_name(tub: dict[str, object]) -> str:
    """Return an equipment nickname, make/model, or type."""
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
    return make_model or _equipment_type(tub)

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




