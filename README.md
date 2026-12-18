# Goobs Spa Manager

Introducing SpaManager!

Simple Databaseless CRM custom built for small Pool/Spa/Hottub Service Businesses.

Built on Python3 Flask with gunicorn. Meant to be host behind Caddy Web Server.

Records link in the following order.

`Customer -> Property -> Hot Tub -> Visit`

## Images

![Dashboard](docs/spa_man_dashboard.png)

![Visit_Record](docs/spa_man_visit_record.png)

### Caddy Example

```txt
spa.example.org {
    reverse_proxy localhost:5280
}
```
