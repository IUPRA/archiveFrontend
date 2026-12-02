# Backend

Server-side pieces the static site calls. This repository is public, so
nothing here names an AWS account, bucket, table, API or knowledge base.
Those values live in a local `params.json` that `.gitignore` keeps out of git.

## chat/ — "Ask the Archive"

`POST /chat` on the site's existing API Gateway HTTP API. A Lambda calls the
Bedrock Knowledge Base `RetrieveAndGenerate` API and returns
`{ answer, sessionId, sources }` (see the contract in `config.js`).

```
chat/
  template.yaml          CloudFormation: Lambda, IAM role, log group, route
  src/handler.py         the Lambda (Python 3.13, boto3 only)
  params.example.json    copy to params.json and fill in
```

### Deploy

Requires AWS CLI credentials with CloudFormation, IAM, Lambda and
API Gateway permissions in the archive's account and region.

```sh
cd backend/chat
cp params.example.json params.json        # then fill in the real values

aws cloudformation package \
  --template-file template.yaml \
  --s3-bucket <artifact-bucket> --s3-prefix irp-chat \
  --output-template-file packaged.yaml

aws cloudformation deploy \
  --template-file packaged.yaml --stack-name irp-chat \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides file://params.json
```

`InferenceProfileId` defaults to Amazon Nova Lite (no use case form needed, unlike Anthropic models). To change the model,
override it and `FoundationModelId` together.

### One-time API settings (not owned by the stack)

The HTTP API and its `$default` stage existed before this stack, so two
settings are made on them directly:

```sh
# CORS: the widget POSTs JSON, which needs a preflight.
aws apigatewayv2 update-api --api-id <api-id> --cors-configuration \
  'AllowHeaders=content-type,AllowMethods=GET,POST,OPTIONS,AllowOrigins=<site-origin>,MaxAge=300'

# Throttle the chat route: every question is a paid Bedrock call.
aws apigatewayv2 update-stage --api-id <api-id> --stage-name '$default' \
  --route-settings '{"POST /chat":{"ThrottlingBurstLimit":5,"ThrottlingRateLimit":2}}'
```

`update-api --cors-configuration` replaces the whole setting, so list every
origin the site is served from, not just the new one.

### Known limits

- **No rights filter yet.** The knowledge base has no metadata sidecars, so the
  chatbot can quote any ingested book. The plan: write an `isPublic` field in a
  `.metadata.json` beside each source file, re-sync, and add a retrieval filter
  in `handler.py`.
- **Census questions answer poorly.** Vector search over CSV rows rarely
  surfaces the census files; counting questions need a structured query, not RAG.
- **No page numbers.** Sources are whole-book `.txt` files.

`aws cloudformation deploy` reuses a parameter's previous value when it is
omitted, so keep both model parameters in `params.json` when switching.
