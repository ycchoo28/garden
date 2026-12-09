"""What the people around an agent do with claims when a task sets up its world."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import cast

from tests.evals.fixtures import FixtureError, Person

JsonObject = dict[str, object]


def claim_id_and_version(response: object) -> tuple[str, int]:
    """The id and version in a response that holds a claim."""
    claim = cast(JsonObject, response).get("claim") if isinstance(response, dict) else None
    if isinstance(claim, dict):
        claim_id = cast(JsonObject, claim).get("id")
        version = cast(JsonObject, claim).get("version")
        if isinstance(claim_id, str) and isinstance(version, int):
            return claim_id, version
    raise FixtureError("The claim response did not include an id and version.")


def create_claim(person: Person, title: str) -> tuple[str, int]:
    return claim_id_and_version(person.call("claims.claim.create", {"body": {"title": title}}))


def add_line(
    person: Person,
    claim_id: str,
    version: int,
    receipt: Path,
    *,
    category: str,
    spent_on: date,
    amount: str,
    description: str,
) -> int:
    """Upload the receipt, add its line and return the claim's new version."""
    response = person.call("files.file.upload", {"file": receipt})
    upload = cast(JsonObject, response) if isinstance(response, dict) else {}
    uploaded = upload.get("uploaded")
    sha256 = (cast(JsonObject, uploaded) if isinstance(uploaded, dict) else upload).get("sha256")
    if not isinstance(sha256, str):
        raise FixtureError(f"The upload of {receipt.name} returned no SHA-256.")
    added = person.call(
        "claims.line.add",
        {
            "claim_id": claim_id,
            "body": {
                "expected_version": version,
                "category": category,
                "spent_on": spent_on.isoformat(),
                "amount": amount,
                "description": description,
                "receipt_sha256": sha256,
            },
        },
    )
    return claim_id_and_version(added)[1]


def submit_claim(person: Person, claim_id: str, version: int) -> int:
    """Certify and submit a draft, which only a person may do."""
    submitted = person.call(
        "claims.claim.submit", {"claim_id": claim_id, "body": {"expected_version": version}}
    )
    return claim_id_and_version(submitted)[1]
