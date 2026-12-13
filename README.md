# Goobs Spa Manager

JSON-backed CRM for spa, hot-tub, and water-fountain businesses.

## Current implementation

- First-administrator setup and password-based login
- Customer, property, hot-tub, and visit management
- Separate one-file-per-record JSON storage
- Atomic JSON writes and encrypted gate/lockbox codes
- Phone-first visit entry with previous-visit prefill
- Visit service/SKU selection with billable values calculated from `sku.ini`
- Dashboard summaries and service prices from `sku.ini`
- Authenticated Settings page showing all `config.ini` and `sku.ini` values
- Customer names split into First Name and Last Name
- Basic phone/email validation and referral-source dropdown
- Native date-picker fields for Customer Start Date and Visit Date
- Native time picker for Visit Time, defaulting new visits to the current local time
- Numeric pH Value field on visits for future charting
- Billing Preference dropdown for customers
- Visit Frequency dropdown for properties
- Property checklist fields for Pets, Water Access, and Power Access with short notes
- Customer Lead Status dropdown
- Preferred Contact Method dropdown with Text as the default
- Customer, Property, Hot Tub, and Visit lists include read-only View pages
- Properties support a Site Nickname
- Hot Tubs support a Tub Nickname
- Hot Tub forms show read-only customer context for the selected property
- Hot Tub cover dimensions use Width, Height, and Depth in inches
- Hot Tub primary sanitizer dropdown and secondary sanitizer checkboxes
- Note fields support at most 512 characters
- Visit records store FC, TC, TA, water temperature, and calcium hardness readings
- Customer, Property, Hot Tub, and Visit lists include read-only View pages
- Structured property address fields: Street Address, Street Address 2, City, State, and ZIP
- Customer, hot-tub, and visit routes are organized into independent blueprints
  with feature-owned templates under `templates/`

The domain remains separate:
`Customer -> Property -> Hot Tub -> Visit`.

## Requirements

- Python 3.10 or newer
- `cryptography`

## Windows setup

From PowerShell in the SpaManager repository directory:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python app.py
```

If PowerShell blocks virtual environment activation, allow scripts for the
current user and retry:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
.\.venv\Scripts\Activate.ps1
```

## Linux setup

From a terminal in the SpaManager repository directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python app.py
```

On minimal Linux installations, install the Python venv package with your
distribution package manager if `python3 -m venv` reports it is missing.

## Run locally

After activating the virtual environment:

```text
python app.py
```

Open `http://127.0.0.1:8080/setup`. On a fresh data directory, create the first
administrator from the setup screen.

The `config.ini` file controls host, port, session lifetime, and the JSON data
directory. Environment variables can override those settings:

- `SPA_MANAGER_HOST`
- `SPA_MANAGER_PORT`
- `SPA_MANAGER_DATA_DIRECTORY`
- `SPA_MANAGER_SESSION_MINUTES`
- `SPA_MANAGER_DATA_KEY`

`SPA_MANAGER_DATA_KEY` must be a valid Fernet key. When it is absent, SpaManager
creates `data/.secret-key` automatically. Back up this key together with the
data directory. Losing it makes encrypted gate and lockbox codes unreadable.

## JSON storage

Each record is stored in its own file:

```text
data/
  customers/<uuid>.json
  properties/<uuid>.json
  hot_tubs/<uuid>.json
  visits/<uuid>.json
  users/<uuid>.json
```

These files are intentionally human-readable. Validate JSON syntax and required
relationships before editing files manually. Atomic writes prevent partial
records, and child records block deletion of a referenced parent.

Visit records retain customer, property, and hot-tub IDs at visit creation.
Changing property ownership therefore does not erase historical visit context.

## Linux systemd service

The example unit is at `example_data/spa_manager.service`. It assumes the
application is deployed at `/opt/spa_manager` and runs as a Linux user named
`spa_manager`.

Create the service account and deployment directory, copy the application, and
install the unit:

```bash
sudo useradd --system --home /opt/spa_manager --shell /usr/sbin/nologin spa_manager
sudo mkdir -p /opt/spa_manager
sudo cp -a . /opt/spa_manager/
sudo chown -R spa_manager:spa_manager /opt/spa_manager
sudo cp example_data/spa_manager.service /etc/systemd/system/spa_manager.service
sudo systemctl daemon-reload
sudo systemctl enable --now spa_manager
sudo systemctl status spa_manager
```

Before starting the service, create `/opt/spa_manager/.env` from
`example_data/example_env`, set a valid `SPA_MANAGER_DATA_KEY`, and restrict
file permissions:

```bash
sudo cp example_data/example_env /opt/spa_manager/.env
sudo chown spa_manager:spa_manager /opt/spa_manager/.env
sudo chmod 600 /opt/spa_manager/.env
```

Generate a Fernet key:

```bash
/opt/spa_manager/.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Put the generated key in `SPA_MANAGER_DATA_KEY` inside `/opt/spa_manager/.env`.
The service reads environment variables with `EnvironmentFile=/opt/spa_manager/.env`.

## Sensitive data

- Passwords are PBKDF2-SHA256 hashes.
- Gate and lockbox codes are encrypted before JSON storage.
- Sensitive values are omitted from logs and list views.
- Payment-card data is not stored locally.

## Release metadata

The repository tracks the application version and last push date in
`release.ini`.

## Validation

```powershell
python -m compileall app.py spa_manager_app.py spa_manager_security.py spa_manager_storage.py blueprints
python -m unittest discover -s tests -v
```
