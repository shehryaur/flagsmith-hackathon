# Flagsmith traps (what Gate B / lint flag)

| Code | Innocent action | Silent consequence | Safe alternative |
|---|---|---|---|
| F1 | Add a segment override (even with the same %-split) to a flag in a running experiment | Each feature state hashes variants with its own seed: ~2/3 of matched identities change variant and Flagsmith counts them as excluded | Deploy to a separate feature, or after the experiment completes, as fixed values |
| F2 | `REGEX` condition | Python engine anchors (`re.match`); Node and most SDKs don't: server and client disagree | Anchor explicitly (`^...$`) or avoid REGEX |
| F3/F4 | Zero-padded id trait (`"0012345"`) with `REGEX`/`IN` | Numeric-looking strings are coerced; condition never matches | Prefix ids with a letter |
| F5 | `IN` on a boolean trait, or an `IN` list sent as a JSON array via raw API | Never matches | `EQUAL "true"`; comma-separated `IN` values |
| F6 | Version compared with `>=` without `:semver` | Lexicographic: `3.10.0 < 3.2.0` | Append `:semver` |
| F7 | Segment override on a multivariate flag without variants | The split stops; matched identities all get one value | Send explicit variants (then F1 applies) or use a separate feature |
| F8 | Create an experiment (not "start") | Identities outside the rollout get control, not "normal behaviour"; rollout serves from *creation* | Treat creation as the go-live moment |
| F9 | Clone an environment | New key in the composite hash: every split reshuffles | Don't compare assignments across clones |
| F10 | Target a cohort with local evaluation | Cohort traits are stripped from the SDK document: never matches locally | Remote evaluation for cohort targeting |
| F11 | Trust SRM on a rollout experiment | SRM uses env-default weights (reset to 0): check is silently off | Compare exposures to the configured split yourself |
| F12 | Create an experiment | Its rollout override has a new seed: everyone is re-bucketed before start | Expect it; never pre-expose |
