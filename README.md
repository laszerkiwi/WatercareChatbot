# Watercare Chatbot

A small AWS website where people can report a Watercare fault. Staff can view
the reports on a password-protected dashboard.

The chatbot does **not** use Flask. AWS API Gateway receives browser requests,
and an AWS Lambda Python function processes them.

## How everything works

```text
Browser
   |
   v
CloudFront and S3  --> serves the website files
   |
   v
API Gateway --> Lambda Python function --> DynamoDB
                                      --> SES email
                                      --> CloudWatch logs
```

1. **CloudFront** provides the public HTTPS website address.
2. **S3** stores the chatbot and dashboard HTML files.
3. **API Gateway** receives form and dashboard requests from the browser.
4. **Lambda** checks the form, saves reports, and returns answers to the browser.
5. **DynamoDB** stores each submitted report.
6. **SES** can send a report email.
7. **CloudWatch** stores Lambda errors and warnings.

## Project files

- `chatbot.html` - Customer fault-report form.
- `dashboard.html` - Staff dashboard.
- `lambda_function.py` - Receives AWS API Gateway requests.
- `app.py` - Report fields, validation, DynamoDB, SQLite, and email functions.
- `template.yaml` - AWS infrastructure definition.
- `deploy.ps1` - Builds and deploys the application.
- `requirements.txt` - Python packages for deployment.
- `test_app.py` - Automated tests.

## Run the tests locally

From PowerShell:

```powershell
py -3 -m unittest test_app.py
```

The tests use a temporary SQLite database. AWS deployments use DynamoDB.

## Deploy to AWS

From the project folder, run:

```powershell
.\deploy.ps1
```

The script:

1. Packages the Python files for Lambda.
2. Creates the AWS resources defined in `template.yaml`.
3. Uploads the website files to S3.
4. Clears the CloudFront cache.
5. Prints the website address.

AWS resources are created in `us-east-2`.

## Form API

AWS API Gateway sends requests to the Lambda function.

### Submit a report

`POST /`

Send an HTML form using `application/x-www-form-urlencoded`. The browser also
uses JSON responses, by setting:

```text
Accept: application/json
X-Requested-With: XMLHttpRequest
```

A successful JSON response is:

```json
{
  "success": true,
  "report_id": "WTR-1234567890"
}
```

Important common fields:

```text
first_name
last_name
phone_number
email_address
relationship_to_property
house_number
street_name
suburb
postcode
fault_type
```

Fault type values:

- `water`
- `wastewater`
- `stormwater`
- `reinstatement`
- `reimbursement`

Water and Wastewater reports also require `fault_details` and answers for the
selected fault subtype. Other fault types do not use those subtype questions.

## Staff dashboard

The dashboard requires a secret token. Get it with:

```powershell
aws ssm get-parameter --region us-east-2 `
  --name /watercare-chatbot/dashboard-secret `
  --with-decryption `
  --query Parameter.Value `
  --output text
```

Open:

```text
https://YOUR-CLOUDFRONT-DOMAIN/dashboard.html?token=YOUR_TOKEN
```

Keep this token private.

The dashboard uses:

- `GET /dashboard?token=YOUR_TOKEN` to open the page.
- `GET /dashboard/data?token=YOUR_TOKEN` to read reports.

It can also send the token in the `X-Dashboard-Token` header.

## Local database behavior

During normal Lambda deployment, `save_report` and `get_reports` use DynamoDB
because the `REPORTS_TABLE` environment variable is configured in AWS.

For local or automated use without AWS DynamoDB, reports are stored in
SQLite:

```text
instance/fault_reports.sqlite3
```

Set `REPORTS_DATABASE` to use a different SQLite file.

## HTTP responses

- `200` - Request succeeded.
- `204` - Browser OPTIONS request succeeded.
- `400` - Form information is missing or invalid.
- `403` - Dashboard token or request origin is not allowed.
- `429` - Too many submissions came from one browser IP address.
- `503` - AWS storage was unavailable.

## Security notes

- CloudFront uses HTTPS.
- The website S3 bucket is private.
- API requests must come from an allowed website origin.
- The dashboard requires a secret token.
- The Lambda function validates required fields and email and phone formats.
- AWS IAM permissions are limited to the required DynamoDB and SES resources.
- Do not commit dashboard tokens, AWS keys, or email credentials.
