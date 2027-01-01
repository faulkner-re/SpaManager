# Goobs Spa Manager

Introducing SpaManager!

Simple CRM custom built for small Pool/Spa/Hottub Service Businesses. Records live in one SQLite file, so there is no database server to run.

Built on Python3 Flask with waitress. Meant to be hosted behind Caddy Web Server.

Records link in the following order.

`Customer -> Property -> Equipment -> Visit`

Equipment is a hot tub, pool or fountain.

Completing a visit schedules the next one from the property's visit frequency, counted from the scheduled date. One Off, or no frequency, schedules nothing. Cancelling a visit ends the schedule until you add a visit again.

Visits can be assigned to a user, and the next scheduled visit keeps the same one. **My visits** on the visit list shows only your own. Deleting a user unassigns their open visits; completed and cancelled ones keep the name.

## Images

![Dashboard](docs/spa_man_dashboard.png)

![Visit_Record](docs/spa_man_visit_record.png)

## Production deployment

For one Linux host with systemd, Python 3 (with `venv`), Git, and [Caddy](https://caddyserver.com/docs/install). The app listens on `127.0.0.1:5280` only; Caddy provides HTTPS.

1. Create the service user.

   ```bash
   sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin spa_manager
   ```

2. Install the code, virtual environment, and directories. The code stays owned by root; the app can write only to `data`.

   ```bash
   sudo git clone https://github.com/faulkner-re/SpaManager /opt/spa_manager
   cd /opt/spa_manager
   sudo python3 -m venv .venv
   sudo .venv/bin/python -m pip install -r requirements.txt
   sudo install -d -m 700 -o spa_manager -g spa_manager data
   sudo install -d -m 700 /var/backups/spa_manager
   ```

3. Create `.env` and generate the encryption key.

   ```bash
   sudo install -m 600 example_data/example_env .env
   .venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   sudoedit /opt/spa_manager/.env    # paste the key after SPA_MANAGER_DATA_KEY=
   ```

   **Save the key in a password manager.** It encrypts gate and lockbox codes, and backups do not include it. Without it those codes cannot be recovered. Never change it once data exists. If `SPA_MANAGER_DATA_KEY` is left empty, the app uses `data/.secret-key` instead (creating it if missing); then store a copy of that file.

4. Install and start the service and the daily backup.

   ```bash
   sudo cp example_data/spa_manager.service example_data/spa_manager-backup.service example_data/spa_manager-backup.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now spa_manager spa_manager-backup.timer
   sudo systemctl status spa_manager
   ```

5. **Before exposing the site,** create the first manager account. Whoever completes `/setup` first owns the app, so it only accepts visitors from the server itself. From your own computer, open an SSH tunnel:

   ```bash
   ssh -L 5280:127.0.0.1:5280 you@your-server
   ```

   Then browse to `http://localhost:5280/setup` and create the account.

6. Point your DNS name at the server, add this to `/etc/caddy/Caddyfile`, and run `sudo systemctl reload caddy`.

   ```txt
   spa.example.org {
       reverse_proxy localhost:5280
   }
   ```

7. Firewall: allow only SSH, 80, and 443. Port 5280 must stay closed to the network. With `ufw`:

   ```bash
   sudo ufw allow OpenSSH
   sudo ufw allow 80,443/tcp
   sudo ufw enable
   ```

Restarting the service logs everyone out, because sessions are kept in memory. After 10 failed logins from one address (or one IPv6 /64 network) within 15 minutes, further logins from it are refused until the window passes (a restart also clears this).

### Protecting the server

Bots attack every public server. The app cannot protect the machine under it, so also:

- Turn off SSH password logins. Confirm that your key works in a second session first, then set `PasswordAuthentication no` in `/etc/ssh/sshd_config` and reload SSH.
- Turn on automatic security updates (Debian/Ubuntu: `sudo apt install unattended-upgrades`).
- Use a unique passphrase from a password manager for every SpaManager account.
- Run the update steps below regularly. They also update the Python packages.

Failed and refused logins are logged with the client address:

```bash
sudo journalctl -u spa_manager | grep Login
```

### Updating

```bash
sudo systemctl start spa_manager-backup
cd /opt/spa_manager
sudo git pull --ff-only
sudo .venv/bin/python -m pip install --upgrade --upgrade-strategy eager -r requirements.txt
sudo cp example_data/spa_manager.service example_data/spa_manager-backup.service example_data/spa_manager-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart spa_manager
```

#### Moving from JSON files to SQLite

Needed once, when updating an install that still stores records as JSON files. Until it is done, the new version refuses to start. Run it after the update steps above:

```bash
sudo -u spa_manager /opt/spa_manager/.venv/bin/python /opt/spa_manager/spa_manager_migrate.py /opt/spa_manager/data
sudo systemctl restart spa_manager
```

It creates `data/spa_manager.db` and prints the number of records copied. If a file is invalid, it names the file and saves nothing. The JSON files are not changed. Once you have checked the records in the app, delete the old folders `customers`, `properties`, `hot_tubs`, `visits` and `users` from `data`.

### Backup

A timer writes `/var/backups/spa_manager/spa_manager-YYYY-MM-DD.tar.gz` daily and deletes archives older than 30 days. They are readable by root only. Each holds a consistent copy of the database, even if the app was in use. Copy them off the server regularly: a backup on the same disk does not survive losing the disk.

```bash
sudo systemctl start spa_manager-backup    # back up now
sudo ls -l /var/backups/spa_manager
```

Managers can turn daily backups off and on in **Settings**. While they are off, systemd skips every run, **including the manual command above and the one in the update steps**, without reporting an error. Existing archives are kept. The timer itself stays active.

### Restore

Replace `YYYY-MM-DD` with the archive date. The current data is moved aside, not deleted.

```bash
sudo systemctl stop spa_manager
sudo mv /opt/spa_manager/data /opt/spa_manager/data.old
sudo tar -xzf /var/backups/spa_manager/spa_manager-YYYY-MM-DD.tar.gz -C /opt/spa_manager
sudo chown -R spa_manager:spa_manager /opt/spa_manager/data
sudo chmod -R u=rwX,go= /opt/spa_manager/data
sudo systemctl start spa_manager
```

`.env` must hold the same key that was in use when the backup was made. If you use the key file instead, copy your saved `.secret-key` into `data` before the `chown`. Once you have checked the restored records, delete `data.old`.

An archive from before the move to SQLite holds JSON files. After restoring one, also run the command in [Moving from JSON files to SQLite](#moving-from-json-files-to-sqlite).

### CSV export and import

For working with customers, properties, equipment and visits in a spreadsheet. Equipment of every type is in `hot_tubs.csv`. **CSV files are not a full backup:** they leave out user accounts and who visits are assigned to.

```bash
cd /opt/spa_manager
sudo .venv/bin/python spa_manager_csv.py export ~/spa_csv    # needs a folder with no earlier export
sudo chown -R "$USER" ~/spa_csv
```

The files hold customer names, addresses and phone numbers. Delete them when you are done.

To import, put any of `customers.csv`, `properties.csv`, `hot_tubs.csv` and `visits.csv` in a folder:

```bash
sudo systemctl start spa_manager-backup
sudo .venv/bin/python spa_manager_csv.py import ~/spa_csv
```

- A row with a known `id` updates that record. Any other row adds one. Nothing is ever deleted.
- Leave `id` blank for a new record and one is generated. Importing that file again adds the record again. To link new records to each other, choose your own IDs: up to 64 letters, digits, `-` or `_`.
- A blank cell clears the saved value. A column you remove from the file leaves saved values alone.
- If any row is invalid, nothing is saved, and the error names the file and row.
- Gate and lockbox codes stay encrypted, and import only with the same encryption key. Enter new codes in the app.
- Save as **CSV UTF-8**. Spreadsheets may reformat dates and drop leading zeros from ZIP codes. Dates must stay `YYYY-MM-DD`.
- An apostrophe before `=`, `+`, `-` or `@` stops spreadsheets from treating text as a formula. Import removes it.

### Uninstall

```bash
sudo bash /opt/spa_manager/basic_uninstall.sh
```

It asks first, then removes the service, `/opt/spa_manager` and the `spa_manager` user. Existing backups stay in `/var/backups/spa_manager`, along with a final archive of the data, `.env` and the encryption key. Add `--purge` to delete all of that too; this cannot be undone. Remove the public site from Caddy yourself.

## License

SpaManager is source-available under the [MIT License with the Commons Clause](LICENSE). You may use it to run your own business, change it, and share it for free. You may not sell it, or charge others for hosting or supporting it.

Versions released before this change were under the Unlicense, and stay that way.
