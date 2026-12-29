from django.views.decorators.debug import sensitive_variables

from viberr_runner.native_contract import digest
from viberr_runner.reference_docs import (
    ISSUE_REFERENCE_BINDING,
    MAX_CATALOG_URLS,
    PUBLIC_ISSUE_REQUIRED,
    ReferenceError,
    scoped_issue_urls,
    validate_catalog,
    validate_documentation_scopes,
)

from .plan_presentation import (
    DOCUMENTATION_CATALOG_INVALID,
    DOCUMENTATION_CATALOG_UNAVAILABLE,
    WorkspaceRedaction,
    documentation_catalog_is_safe,
)


@sensitive_variables()
def approved_documentation(project, redaction, *, secrets=()):
    from .services import RunConflict

    try:
        urls = validate_catalog(project.documentation_urls)
        scopes = validate_documentation_scopes(project.documentation_scopes)
    except ReferenceError:
        raise RunConflict(DOCUMENTATION_CATALOG_INVALID) from None
    if not documentation_catalog_is_safe(
        [*urls, *scopes], redaction=redaction, secrets=secrets
    ):
        raise RunConflict(DOCUMENTATION_CATALOG_UNAVAILABLE)
    return urls, scopes


@sensitive_variables()
def freeze_documentation(item, *, allow_issue_references):
    project = item.project
    if not (project.documentation_urls or project.documentation_scopes):
        return {}
    redaction = WorkspaceRedaction()
    secrets = (str(item.claim_token), item.claim_token.hex)
    exact, scopes = approved_documentation(project, redaction, secrets=secrets)
    urls = exact.copy()
    source = item.source_snapshot
    revision = item.issue_revision
    if (
        allow_issue_references
        and scopes
        and len(urls) < MAX_CATALOG_URLS
        and item.source_metadata.get("public_repository") is True
        and revision
        and source.get("revision") == revision
        and source.get("body") == item.source_metadata.get("body")
    ):
        for url in scoped_issue_urls(source.get("body"), scopes):
            if url not in urls and documentation_catalog_is_safe(
                [url], redaction=redaction, secrets=secrets
            ):
                urls.append(url)
                if len(urls) == MAX_CATALOG_URLS:
                    break
    if not urls:
        return {}
    snapshot = {
        "documentation_urls": urls,
        "documentation_access_version": project.documentation_access_version,
    }
    if urls != exact:
        snapshot[ISSUE_REFERENCE_BINDING] = {
            "issue_revision": revision,
            "scopes_digest": digest(scopes),
        }
    return snapshot


@sensitive_variables()
def catalog_matches_approval(run, redaction):
    from .services import RunConflict

    project = run.item.project
    snapshot = run.configuration_snapshot
    urls = snapshot["documentation_urls"]
    if not documentation_catalog_is_safe(urls, redaction=redaction):
        raise RunConflict(DOCUMENTATION_CATALOG_UNAVAILABLE)
    if ISSUE_REFERENCE_BINDING not in snapshot:
        return urls == project.documentation_urls
    metadata = run.item.source_metadata
    if metadata.get("public_repository") is not True:
        raise RunConflict(PUBLIC_ISSUE_REQUIRED)
    exact, scopes = approved_documentation(project, redaction)
    source = run.source_snapshot
    revision = run.item.issue_revision
    prefix_length = len(exact)
    return (
        urls[:prefix_length] == exact
        and len(urls) > prefix_length
        and revision == source.get("revision")
        and source.get("body") == metadata.get("body")
        and snapshot[ISSUE_REFERENCE_BINDING]
        == {"issue_revision": revision, "scopes_digest": digest(scopes)}
        and set(urls[prefix_length:]).issubset(
            scoped_issue_urls(source.get("body"), scopes)
        )
    )
