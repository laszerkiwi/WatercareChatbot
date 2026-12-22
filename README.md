# Watercare Chatbot

A small AWS website where people can report a Watercare fault.

AWS API Gateway receives browser requests,
and an AWS Lambda Python function processes them.

## The whole process, step by step

The application has two separate parts:

1. **The website**, which customers see in their browser.
2. **The AWS API and Lambda code**, which receives requests, checks data, and
   stores reports.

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
   |
   | Deployment
   v
deploy.ps1 --> website files copied to S3
         --> Lambda package deployed by CloudFormation
```

### 1. A person opens the website

The browser requests the website address from **CloudFront**. CloudFront acts
as the public HTTPS entrance to the application. It gets the HTML and JavaScript
files from a private **S3 bucket**.

The bucket is private, so people cannot bypass CloudFront and browse its files
directly. CloudFront uses an Origin Access Control to read the files from S3.

The main website files are:

- `chatbot.html`, for the standard form and AI-assisted fault report.
- `favicon.ico`, for the browser icon.

### 2. The website asks API Gateway for an API operation

During deployment, the AWS API Gateway address is put into the HTML files.
When the customer clicks Submit, JavaScript sends the fault report to that API
address.

API Gateway does not store the reports or run the business logic itself. It
passes HTTP requests to **Lambda**.

On page load, customers choose **Standard form** or **AI assistant**. Standard
form keeps the existing dynamic workflow. In AI assistant mode, customers enter a free-text fault description. Amazon
Bedrock extracts explicitly stated values into the existing form fields using
a Claude structured-output JSON schema. The model response has the fixed
`fault_type`, `water_fault_type`, `wastewater_fault_type`, and `answers` keys;
`answers` contains values for active form fields. For each turn, `/api/chat`
merges extracted values with the form state and asks the Python rules engine
for required fields. The backend displays that field's existing form label as
the next question. The assistant repeats this process until the required
values are complete, then submits through the same validation and storage path
as Standard form. Priority and fault codes continue to be assigned only by
the Python rules engine; urgency and all other Watercare business rules also
remain in `app.py`. Claude only extracts and structures customer-provided
information and cannot choose required fields or the next question.

Bedrock may take up to 90 seconds to compile a structured-output schema the
first time it is used. The Bedrock client and Lambda execution timeouts allow
for this; API Gateway HTTP APIs still have a 30-second integration limit, so
the initial customer request can time out while the schema is being compiled.
Retrying after compilation should use Bedrock's cached schema.

The Bedrock model is selected at deployment through the required
`BEDROCK_MODEL_ID` environment variable. The ID is not hardcoded in Python or
the CloudFormation template. `BedrockService` reads it at runtime, so changing
models requires configuration only. For the existing `us-east-2` deployment, the configured model is
[Claude Haiku 4.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-haiku-4-5.html)
through the US inference profile:

```powershell
$env:BEDROCK_MODEL_ID = 'us.anthropic.claude-haiku-4-5-20251001-v1:0'
.\deploy.ps1
```

The US inference profile may route requests to other US regions. Confirm model
access, nonzero account-level request and token quotas, and data residency
requirements before deployment. `AI_REGION`, `AI_MAX_TOKENS`, and
`AI_TEMPERATURE` configure the runtime client and response generation. The
Lambda role is scoped to the configured model or inference profile. If Bedrock
is unavailable, customers can still use Standard form.

### 3. Lambda receives the request

The Lambda function is defined in `lambda_function.py`. AWS starts it with the
API Gateway request and calls `lambda_handler`.

Lambda reads:

- The HTTP method, such as GET, POST, or OPTIONS.
- The request path, such as `/`.
- The form fields sent by the browser.
- The browser headers, Origin, and source IP address.

It then sends the request to the correct part of the application.

### 4. A customer report is checked

For a report submitted to `POST /`, `lambda_function.py` places the form values
in a report dictionary.

`app.py` then checks the report:

1. The fault type is allowed.
2. The relationship to the property is allowed.
3. All required common fields have values.
4. Water or Wastewater reports have their subtype and required follow-up
   answers.
5. The phone number contains numbers only.
6. The email address has a valid basic format.
7. Fault details are no more than 1000 characters.

If anything is wrong, Lambda returns HTTP 400 with an explanation. The browser
shows the explanation without saving a report.

### 5. Lambda limits repeated submissions

Lambda keeps a short list of recent submission times for each browser IP address.
The default limit is 20 submissions in 60 seconds.

When the limit is reached, Lambda returns HTTP 429 and a `Retry-After` value.
The limits are set by:

- `RATE_LIMIT_REQUESTS`
- `RATE_LIMIT_WINDOW_SECONDS`

This protection is process-local. During an AWS deployment, Lambda instances
can be started or stopped independently, so API Gateway throttling also applies
as the main deployment-wide limit.

### 6. The valid report is saved

Lambda calls `save_report` in `app.py`.

In AWS, it:

1. Creates a report ID such as `WTR-1234567890`.
2. Adds the current UTC timestamp.
3. Writes the complete report item to **DynamoDB**.

The DynamoDB table uses `report_id` as its unique key. Each report is one item.

In local tests or local development, Lambda's request code instead uses a
SQLite database if `REPORTS_TABLE` is not set. This makes it possible to test
report validation without an AWS DynamoDB table.

### 7. A report email can be sent

If `SES_ENABLED` is `true` and the fault is Water or Wastewater, Lambda calls
`send_email` after the report has been saved.

Amazon SES sends the notification to the configured recipient. If email
delivery fails, the DynamoDB report remains saved and Lambda logs the email
error.
The email groups the customer's contact information and fault address under
**Customer Details**. Under **Fault Details**, it includes the fault type,
priority, code, answered fault questions, and the customer's fault details. If
no fault details were entered, the Details line is left empty.

### 8. Lambda returns the result

A successful request returns:

```json
{
  "success": true,
  "report_id": "WTR-1234567890"
}
```

The browser displays a confirmation. Validation and storage failures return a
suitable HTTP status and explanation. If email delivery fails after a report
is saved, Lambda logs the email error and the API still returns success.
For Water and Wastewater reports with an assigned priority, the browser's
confirmation also shows the expected response timeframe from the backend
priority rules: P5 is 3 working days, P4 is 24 hours, P2 is 4 hours, and P1 is
1 hour.

CloudWatch receives Lambda logs, including saved-report warnings, email errors,
storage errors, and invalid submissions.

### 9. AWS deployment creates the environment

The CloudFormation template in `template.yaml` defines:

- A DynamoDB report table.
- A private S3 website bucket.
- A CloudFront distribution.
- API Gateway HTTP API routes.
- The Lambda function and its Python runtime.
- IAM permissions for DynamoDB and SES.
- CloudFront, API Gateway, Lambda, DynamoDB, and SES settings.

`deploy.ps1` packages the Python files, deploys that template, uploads the
website, and invalidates CloudFront so updated files are shown promptly.

The address map loads the Google Maps JavaScript API asynchronously and uses
advanced markers. It currently uses Google's `DEMO_MAP_ID` temporarily; replace
it with a Map ID from the Google Cloud project used by the Maps API key when
one is available.

```text
Developer computer
   |
   | run deploy.ps1
   v
Package Python and HTML
   |
   v
AWS CloudFormation / SAM
   |
   +--> API Gateway
   +--> Lambda
   +--> DynamoDB
   +--> S3 and CloudFront
   +--> IAM permissions
   |
   v
Website available on CloudFront HTTPS address
```

## Complete request examples

### Customer form request

```text
Browser -> CloudFront/S3 -> chatbot.html
Browser -> API Gateway POST /
API Gateway -> Lambda
Lambda -> app.py validation
Lambda -> DynamoDB PutItem
Lambda -> SES email
Lambda -> Browser JSON response
```

## Project files

- `chatbot.html` - Customer fault-report form.
- `lambda_function.py` - Receives AWS API Gateway requests.
- `app.py` - Report fields, validation, DynamoDB, SQLite, and email functions.
- `bedrock_service.py` - Configures the Bedrock runtime client and JSON inference.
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

Current deployment:

- Website: <https://d1ytz63arw6lol.cloudfront.net>
- API base URL: <https://k6au85j6e1.execute-api.us-east-2.amazonaws.com>
- CloudFormation stack: `WatercareChatbotServerless`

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

### AI assistant

`POST /api/chat` accepts the new message, the collected form values, the active
form schema, and the field the previous assistant message asked for. The
backend—not Claude—chooses the next required field:

```json
{
  "message": "Water pouring out beside meter box",
  "question_field": "",
  "current_fields": {
    "first_name": "Test",
    "last_name": "Customer",
    "email_address": "customer@example.com",
    "phone_number": "0212345678",
    "relationship_to_property": "owner",
    "house_number": "12",
    "street_name": "Example Street",
    "suburb": "Example",
    "postcode": "1010",
    "fault_type": "water",
    "water_fault_type": "",
    "fault_details": ""
  },
  "field_schema": [
    {
      "name": "water_fault_type",
      "label": "What sort of water fault?",
      "type": "select",
      "options": [
        {"value": "water-leak", "label": "Water leak"}
      ]
    },
    {
      "name": "fault_details",
      "label": "Tell us what happened",
      "type": "textarea",
      "options": []
    },
    {
      "name": "water_leak_location",
      "label": "Where is the leak located?",
      "type": "select",
      "options": [
        {"value": "meter-box-road", "label": "Between the meter and road"},
        {"value": "inside-meter-box", "label": "Inside the meter box"}
      ]
    }
  ]
}
```

```json
{
  "reply": "Where is the leak located?",
  "extracted_data": {
    "water_fault_type": "water-leak"
  },
  "next_missing_field": "water_leak_location"
}
```

The endpoint accepts messages up to 1000 characters and uses the assistant
rate limit. Extracted data is restricted to known report fields; `priority` and
`fault_code` remain the responsibility of the Python rules engine. The client
resends current form state on each turn; the backend does not persist customer
conversation data.

`POST /api/assistant/extract` and `POST /api/required-fields` remain available
as separate lower-level API operations.

`POST /api/required-fields` accepts a partial report object and returns the
required values still missing according to the existing Python rules engine:
the returned list reflects all required fields that are still empty in that
request, including common contact fields when they have not been provided. If
only the following values are missing, the response is:

```json
{
  "missing_fields": [
    "water_leak_location",
    "water_leak_rate"
  ]
}
```

This response depends on the report values already provided. The assistant
repeats extraction and required-field checks until no required values remain,
then submits through the regular report endpoint.

Fault type values:

- `water`
- `wastewater`
- `stormwater`
- `reinstatement`
- `reimbursement`

Water and Wastewater reports also require `fault_details` and answers for the
selected fault subtype. Other fault types do not use those subtype questions.

## Local database behavior

During normal Lambda deployment, `save_report` uses DynamoDB because the
`REPORTS_TABLE` environment variable is configured in AWS.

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
- `403` - Request origin is not allowed.
- `429` - Too many submissions came from one browser IP address.
- `503` - AWS storage was unavailable.

## Security notes

- CloudFront uses HTTPS.
- The website S3 bucket is private.
- API requests must come from an allowed website origin.
- The Lambda function validates required fields and email and phone formats.
- AWS IAM permissions are limited to the required DynamoDB and SES resources.
- Do not commit AWS keys or email credentials.
