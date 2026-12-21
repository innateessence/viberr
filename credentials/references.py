def snapshot_credential_ids(snapshot):
    return {
        value
        for field, value in snapshot.get("effective", {}).items()
        if field.endswith("credential_id")
        and type(value) is int
        and not (
            snapshot.get("execution_kind") == "native" and field.startswith("research_")
        )
    }


def snapshot_redaction_credential_ids(snapshot):
    """Include the publication selection that is scoped to the filing endpoint."""
    references = snapshot_credential_ids(snapshot)
    filing = snapshot.get("filing")
    if (
        snapshot.get("execution_kind") == "native"
        and isinstance(snapshot.get("analysis"), dict)
        and isinstance(filing, dict)
    ):
        reference = filing.get("credential_id")
        if type(reference) is int and 0 < reference < 2**63:
            references.add(reference)
    return references


def configuration_credential_ids(document):
    references = {
        row["id"]
        for row in document.get("credentials", [])
        if type(row.get("id")) is int
    }
    references.update(document.get("redaction_credential_ids", ()))
    references.update(
        snapshot_credential_ids({"effective": document.get("global", {})})
    )
    for project in document.get("projects", []):
        references.update(
            snapshot_credential_ids({"effective": project.get("effective", {})})
        )
    return references
