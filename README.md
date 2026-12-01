# AI ATC Training System

Practice ATC radio communications with AI-powered scenarios.

## Features

- **Training Scenarios**: Pattern work, ground ops, flight following, emergencies
- **Text Input**: Type transmissions or click quick suggestions
- **AI Responses**: Realistic ATC powered by OpenAI GPT-4
- **Demo Mode**: Works offline with pre-programmed responses

## Quick Start

```bash
# Run locally
python3 -m http.server 8000
# Visit http://localhost:8000
```

## Backend (Optional)

For AI-powered responses, deploy the Lambda backend:

```bash
cd backend
export EXPECTED_AWS_ACCOUNT=YOUR_PERSONAL_AWS_ACCOUNT_ID
./deploy.sh
```

Then update `config.js` with your API endpoint.

The backend uses a shared DynamoDB quota before any external call. Defaults allow 10 requests per minute and 120 per day per network client. A global limit allows 500 requests per day. These limits include chart requests. IPv6 clients share a /64 network allowance.

The gateway also limits traffic to one request per second, with a burst of five. The deployment adds a two-execution Lambda reservation when the account quota permits it. Configure lower limits through the function environment if needed. The deployment preserves existing secrets and refuses a different AWS account.

Requests fail closed if the quota store, request identity, or quota settings are unavailable. No raw IP address enters the quota table. Invalid or oversized input never reaches an external service. The API returns `429` with `Retry-After` when a quota runs out.

Anonymous access remains available within these limits. A caller can exhaust that allowance, so a public demo is not suitable for guaranteed availability.

To run the offline security tests after installing the backend requirements:

```sh
cd backend
python3 -m unittest -v test_request_security.py
```

## Structure

```
AI_ATC/
├── index.html        # Main interface
├── app.js            # App logic
├── styles.css        # Styles
├── scenarios-config.js  # Training scenarios
├── core.js           # Settings & progress
├── config.js         # API config
└── backend/          # AWS Lambda (optional)
```

## License

MIT
