# Goobs Spa Manager

JSON-backed CRM for spa, hot-tub, and water-fountain businesses.


The domain remains separate:
`Customer -> Property -> Hot Tub -> Visit`.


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
