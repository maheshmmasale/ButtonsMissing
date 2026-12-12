# #35 · Deferred external workflow mirroring, 12 December 2026

Keep Postgres authoritative for this run. Skip external workflow writes until we
can tie one to a real mission. This is the decision option in #35. Durable judging
evidence remains missing. No claim of an integration or of automatic portal tracing.

The [event resources](https://mntnview-hack.durableintel.com/resources) recommend
workflows and recovery traces. The kickoff described a portal connection. Neither
proves that a specific transition reached Durable. Both independent reviewers
flagged this risk. The deployed ground segment returned HTTP 404 for GET /missions
and one receipt at tick 865 with an empty command ID. The repository has the route
in ground_segment/api.py. Its deployment scripts configure a key, but the supervisor
has no workflow client. An unrelated demonstration write would prove connectivity
only and introduce a second failure path during live operations.

Revisit after the mission API is deployed. Find an instance in the portal for a
known mission. Match mission ID, epoch, step and receipt to the Postgres record.
If missing, verify the event workspace, API contract and credit price before
adding an asynchronous mirror. Start once per epoch and mission, signal once per
committed transition, then read back the final state. Replay a duplicate and a
restart. Require one transition and zero extra simulator actions. Save a redacted
trace screenshot showing the matching IDs. Keep provider errors off the write path.
