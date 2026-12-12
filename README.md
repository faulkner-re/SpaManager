# Goobs Spa Manager

Multi-Use Platform for Spa, Hot Tub, and Water Fountain Businesses.

## Features

- Customer Relationship Management (CRM)
- Appointment Scheduling
- Service Tracking
- Invoicing and Payments
- Reporting and Analytics
- Property Management
- Visit Management

### Installation

1. Clone the repository: `git clone https://github.com/FaulknerReliabilityEngineering/SpaManager.git`
2. Navigate to the project directory: `cd SpaManager`
3. Install dependencies: `pip install -r requirements.txt`
4. Run the application: `python app.py`

Build it around four linked records: Customer → Property → Hot Tub → Visit. Keep them separate, because one customer may have two properties, and a tub can change owners when a house sells.

Make the visit screen phone-first. She'll be using it with wet hands, so use big buttons and prefill from the last visit.

Treat gate codes as sensitive: require logins and encrypt them. Let Square or Stripe hold all card data.
Keep a timestamped history of readings and chemicals. It's your evidence if a customer disputes damage or water quality.
