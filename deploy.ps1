$ErrorActionPreference = 'Stop'
$ProjectRoot = $PSScriptRoot
$PackageDir = Join-Path $ProjectRoot '.lambda-package'
$ZipPath = Join-Path $ProjectRoot 'watercare-chatbot.zip'
Remove-Item $PackageDir, $ZipPath -Recurse -Force -ErrorAction SilentlyContinue
New-Item $PackageDir -ItemType Directory | Out-Null
py -3 -m pip install --platform manylinux2014_x86_64 --python-version 312 --implementation cp --only-binary=:all: --target $PackageDir -r (Join-Path $ProjectRoot 'requirements.txt')
Copy-Item (Join-Path $ProjectRoot 'app.py'),(Join-Path $ProjectRoot 'lambda_function.py'),(Join-Path $ProjectRoot 'chatbot.html'),(Join-Path $ProjectRoot 'dashboard.html') $PackageDir
Compress-Archive -Path (Join-Path $PackageDir '*') -DestinationPath $ZipPath
$account = aws sts get-caller-identity --query Account --output text
$dashboardSecretParameter = "/watercare-chatbot/dashboard-secret"
$googleMapsKeyParameter = "/watercare-chatbot/google-maps-api-key"
$dashboardSecretExists = aws ssm describe-parameters --region us-east-2 --parameter-filters "Key=Name,Option=Equals,Values=$dashboardSecretParameter" --query 'Parameters[0].Name' --output text
if ([string]::IsNullOrWhiteSpace($dashboardSecretExists) -or $dashboardSecretExists -eq 'None') {
    $dashboardSecret = -join (1..4 | ForEach-Object { [guid]::NewGuid().ToString('N') })
    aws ssm put-parameter --region us-east-2 --name $dashboardSecretParameter --type SecureString --value $dashboardSecret
}
else {
    $dashboardSecret = aws ssm get-parameter --region us-east-2 --name $dashboardSecretParameter --with-decryption --query Parameter.Value --output text
}
$googleMapsKeyExists = aws ssm describe-parameters --region us-east-2 --parameter-filters "Key=Name,Option=Equals,Values=$googleMapsKeyParameter" --query 'Parameters[0].Name' --output text
if ($env:GOOGLE_MAPS_API_KEY) {
    aws ssm put-parameter --region us-east-2 --name $googleMapsKeyParameter --type SecureString --value $env:GOOGLE_MAPS_API_KEY --overwrite
}
elseif ([string]::IsNullOrWhiteSpace($googleMapsKeyExists) -or $googleMapsKeyExists -eq 'None') {
    $env:GOOGLE_MAPS_API_KEY = ""
}
else {
    $env:GOOGLE_MAPS_API_KEY = aws ssm get-parameter --region us-east-2 --name $googleMapsKeyParameter --with-decryption --query Parameter.Value --output text
}
$bucket = "watercare-chatbot-deploy-$account"
$ErrorActionPreference = 'Continue'
aws s3api head-bucket --bucket $bucket 2>$null
$bucketMissing = $LASTEXITCODE -ne 0
$ErrorActionPreference = 'Stop'
if ($bucketMissing) { aws s3api create-bucket --bucket $bucket --region us-east-2 --create-bucket-configuration LocationConstraint=us-east-2 }
aws cloudformation package --template-file (Join-Path $ProjectRoot 'template.yaml') --s3-bucket $bucket --output-template-file (Join-Path $ProjectRoot 'packaged.yaml')
if ($LASTEXITCODE -ne 0) { throw "CloudFormation package failed." }
aws cloudformation deploy --template-file (Join-Path $ProjectRoot 'packaged.yaml') --stack-name WatercareChatbotServerless --capabilities CAPABILITY_IAM --parameter-overrides "DashboardSecret=$dashboardSecret"
if ($LASTEXITCODE -ne 0) { throw "CloudFormation deployment failed. Review the stack events and output above." }
$api = aws cloudformation describe-stacks --stack-name WatercareChatbotServerless --query "Stacks[0].Outputs[?OutputKey=='ApiUrl'].OutputValue" --output text
$bucket = aws cloudformation describe-stacks --stack-name WatercareChatbotServerless --query "Stacks[0].Outputs[?OutputKey=='WebsiteBucketName'].OutputValue" --output text
$tempFile = Join-Path $env:TEMP "watercare-chatbot-$PID.html"
$frontendNotice = '{% if error %}{{ error }}{% elif success %}Report {{ success }} was saved.{% else %}Complete every field so your report can be reviewed quickly.{% endif %}'
$googleMapsApiKey = if ($env:GOOGLE_MAPS_API_KEY) { $env:GOOGLE_MAPS_API_KEY } else { '__GOOGLE_MAPS_API_KEY__' }
(Get-Content (Join-Path $ProjectRoot 'chatbot.html') -Raw).Replace('__API_URL__', $api).Replace('__GOOGLE_MAPS_API_KEY__', $googleMapsApiKey).Replace($frontendNotice, 'Complete every field so your report can be reviewed quickly.') | Set-Content $tempFile -NoNewline
aws s3 cp $tempFile "s3://$bucket/chatbot.html"
aws s3 cp $tempFile "s3://$bucket/index.html"
$dashboardTempFile = Join-Path $env:TEMP "watercare-dashboard-$PID.html"
(Get-Content (Join-Path $ProjectRoot 'dashboard.html') -Raw).Replace('__DASHBOARD_API_URL__', $api) | Set-Content $dashboardTempFile -NoNewline
aws s3 cp $dashboardTempFile "s3://$bucket/dashboard.html" --content-type "text/html"
Remove-Item $dashboardTempFile -Force
aws s3 cp (Join-Path $ProjectRoot 'favicon.ico') "s3://$bucket/favicon.ico" --content-type "image/vnd.microsoft.icon"
Remove-Item $tempFile -Force
$url = aws cloudformation describe-stacks --stack-name WatercareChatbotServerless --query "Stacks[0].Outputs[?OutputKey=='WebsiteUrl'].OutputValue" --output text
$distributionId = aws cloudformation describe-stacks --stack-name WatercareChatbotServerless --query "Stacks[0].Outputs[?OutputKey=='WebsiteDistributionId'].OutputValue" --output text
if ($distributionId) {
    aws cloudfront create-invalidation --distribution-id $distributionId --paths "/*"
}
Write-Host "Watercare Chatbot deployed at: $url"
