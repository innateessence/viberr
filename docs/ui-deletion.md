# Delete through the UI

Queue rows, projects, connections, code runners, and schedules have a Delete
link. Each opens a confirmation page with the affected object, consequences,
Cancel, and a CSRF-protected Delete button. Opening a page never deletes anything.

- Deleting a code runner removes that profile. The shared machine identity and
  run history remain. Finish or reconcile the profile's active work and pending
  publications first. The built-in default profile cannot be deleted.
- Deleting an assigned schedule requires choosing another schedule for all its
  runners. Their other settings stay intact; the new schedule applies at their
  next processing gate. The built-in Always on schedule is required for new
  runners and cannot be deleted.
- Deleting a connection removes its preflight grants and clears matching
  project runner overrides. Deleting the **GitHub API credential** in **Settings**
  clears that selection and turns off **Monitored** on projects without a
  reserved credential. Deleting a project's **Reserved GitHub credential**
  clears that selection and turns off **Monitored** for that project. Both
  changes preserve the project's workflow switches.
- Deleting a GitHub read or publication connection disables and pauses
  profiles that select it directly. Deleting a model connection disables the
  routes that lose their connection. Independent routes and routes backed by an
  approved project override can stay available. A profile that loses its last
  route is disabled and paused.
- Active runs using a connection block deletion. If retained runs reference
  it, access is revoked and encrypted material and rotations are kept for
  history redaction. Otherwise its secret and saved versions are erased. A
  deleted name can be reused. Provider-side credentials require separate
  revocation.
- Deleting a project stops discovery, removes its runner overrides, and removes
  its work from the queue. Running work must first be stopped and reconciled.
  Project and item records needed by run history remain readable through history.
  The remote repository and issues are unchanged.
- Deleting a work item removes it from queue views and claims, including imported
  issues and work with finished attempts. Running work cannot be deleted. An
  imported issue stays open remotely; a local marker prevents later syncs from
  adding it again. Deleted items cannot be retried from retained run history.

Removed projects and work items use deletion timestamps. Normal model queries,
forms, APIs, configuration snapshots, and discovery exclude them. Historical
foreign keys use the unfiltered base manager. Deleted credentials are excluded
from normal queries and secret delivery; redaction explicitly includes retained
credential material. Existing ORM hard-deletion protections are preserved.
Deletion shares the existing controller, configuration, project, and claim locks.
Stale claims and saves cannot restore deleted records.
