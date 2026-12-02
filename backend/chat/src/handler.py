"""
POST /chat: the "Ask the Archive" widget's backend.

The browser cannot call Bedrock: every Bedrock request must be SigV4-signed,
and no AWS credential belongs in a public page. This Lambda sits behind the
HTTP API and does one RetrieveAndGenerate against the archive's Knowledge Base.

Contract (see config.js, CHAT_API_URL):

    POST { question, sessionId? }
    ->   200 { answer, sessionId, sources: [ { documentId, title, page } ] }
         400 bad input, 429 busy, 502 upstream failure

Nothing account-specific is in this file. Every identifier comes from the
environment, which the CloudFormation template fills from deploy-time
parameters, because this file is in a public repository.

CORS is configured on the HTTP API itself (CorsConfiguration), which answers
the preflight and adds the response headers, so this handler sets none.

Environment:
    KB_ID           Knowledge Base id
    MODEL_ARN       inference profile ARN used for generation
    CATALOG_TABLE   DynamoDB catalog, for source titles (PK=DOC#{id}, SK=METADATA)
    NUM_RESULTS     chunks retrieved per question (default 6)
"""

import json
import logging
import os
import re

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

KB_ID = os.environ["KB_ID"]
MODEL_ARN = os.environ["MODEL_ARN"]
CATALOG_TABLE = os.environ["CATALOG_TABLE"]
NUM_RESULTS = int(os.environ.get("NUM_RESULTS", "6"))

MAX_QUESTION = 1000
# Bedrock's own pattern for a RetrieveAndGenerate session id.
SESSION_RE = re.compile(r"^[0-9a-zA-Z._:-]{1,100}$")
# documentId as it appears in a KB source key:
#   .../kb-books-full/irp-books-000011/irp-books-000011.txt
#   .../dataset-csv/irp-cens-000001.csv
DOC_ID_RE = re.compile(r"/(irp-[a-z]+-\d{6})(?:/|\.)")

# Retries stay low: API Gateway gives up at 30 s, and a retry that finishes
# after that is billed but never seen.
_cfg = Config(retries={"max_attempts": 2, "mode": "standard"}, read_timeout=25)
agent_rt = boto3.client("bedrock-agent-runtime", config=_cfg)
ddb = boto3.client("dynamodb", config=_cfg)

# The prompt deliberately states no facts about the collection (years held,
# counts, titles): the model repeats anything written here as if it had been
# retrieved, which produces confident answers with citations that do not
# support them.
PROMPT = """You are the reference assistant for the Bastrop County Archive, a \
collection of digitised books and census datasets about Bastrop County, Texas.

Answer the visitor's question using only the search results below. If the \
results do not contain the answer, say plainly that the archive does not \
appear to cover it; do not guess or use outside knowledge. Keep answers \
concise: a short paragraph or two, in plain prose without markdown headings \
or bullet lists. When a question asks for exact counts or totals from census \
data, say that the figures come from excerpts and may be incomplete.

Search results:
$search_results$

$output_format_instructions$"""


def _resp(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def _parse(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        return None, None, "Request body must be JSON."
    if not isinstance(body, dict):
        return None, None, "Request body must be a JSON object."

    q = body.get("question")
    if not isinstance(q, str) or not q.strip():
        return None, None, "A question is required."
    q = q.strip()
    if len(q) > MAX_QUESTION:
        return None, None, f"Questions are limited to {MAX_QUESTION} characters."

    sid = body.get("sessionId")
    if sid is not None and (not isinstance(sid, str) or not SESSION_RE.match(sid)):
        sid = None  # unusable id: start a fresh thread rather than refuse
    return q, sid, None


def _rag(question, session_id):
    req = {
        "input": {"text": question},
        "retrieveAndGenerateConfiguration": {
            "type": "KNOWLEDGE_BASE",
            "knowledgeBaseConfiguration": {
                "knowledgeBaseId": KB_ID,
                "modelArn": MODEL_ARN,
                "retrievalConfiguration": {
                    "vectorSearchConfiguration": {"numberOfResults": NUM_RESULTS}
                },
                "generationConfiguration": {
                    "promptTemplate": {"textPromptTemplate": PROMPT},
                    "inferenceConfig": {
                        "textInferenceConfig": {"maxTokens": 700, "temperature": 0.2}
                    },
                },
            },
        },
    }
    if session_id:
        req["sessionId"] = session_id
    return agent_rt.retrieve_and_generate(**req)


def _doc_ids(res):
    """Distinct documentIds cited by the answer, in citation order."""
    seen = []
    for c in res.get("citations") or []:
        for ref in c.get("retrievedReferences") or []:
            uri = ((ref.get("location") or {}).get("s3Location") or {}).get("uri", "")
            m = DOC_ID_RE.search(uri)
            if m and m.group(1) not in seen:
                seen.append(m.group(1))
    return seen


def _titles(doc_ids):
    """documentId -> dcTitle. A missing title is cosmetic, never an error."""
    if not doc_ids:
        return {}
    try:
        res = ddb.batch_get_item(RequestItems={CATALOG_TABLE: {
            "Keys": [{"PK": {"S": f"DOC#{d}"}, "SK": {"S": "METADATA"}} for d in doc_ids[:100]],
            "ProjectionExpression": "PK, dcTitle",
        }})
    except ClientError as e:
        log.warning("title lookup failed: %s", e.response["Error"]["Code"])
        return {}
    out = {}
    for it in res.get("Responses", {}).get(CATALOG_TABLE, []):
        pk = it.get("PK", {}).get("S", "")
        title = it.get("dcTitle", {}).get("S")
        if pk.startswith("DOC#") and title:
            out[pk[4:]] = title
    return out


def lambda_handler(event, context):
    question, session_id, err = _parse(event)
    if err:
        return _resp(400, {"error": err})

    try:
        try:
            res = _rag(question, session_id)
        except ClientError as e:
            # An expired (24 h) or foreign session id comes back as a
            # ValidationException. Restart the thread instead of failing it.
            if session_id and e.response["Error"]["Code"] == "ValidationException":
                log.info("session rejected, restarting thread")
                res = _rag(question, None)
            else:
                raise
    except ClientError as e:
        code = e.response["Error"]["Code"]
        log.error("retrieve_and_generate failed: %s %s", code, e.response["Error"].get("Message"))
        if code in ("ThrottlingException", "ServiceQuotaExceededException"):
            return _resp(429, {"error": "busy"})
        return _resp(502, {"error": "upstream"})

    ids = _doc_ids(res)
    titles = _titles(ids)
    sources = [{"documentId": d, "title": titles.get(d), "page": None} for d in ids]

    log.info("answered: %d chars, %d sources", len(res.get("output", {}).get("text", "")), len(sources))
    return _resp(200, {
        "answer": res.get("output", {}).get("text", ""),
        "sessionId": res.get("sessionId"),
        "sources": sources,
    })
