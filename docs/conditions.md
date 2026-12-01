# Knowledge conditions v0.1

Situational knowledge ("in situation X do Y, but not when Z") carries two optional fields:

- `applies_when`: a condition that must match the caller's situation.
- `counterconditions`: a list of conditions; if **any** matches, the knowledge is suppressed.

The grammar is deterministic and has no model or natural-language evaluation. The SSOT is [`schemas/knowledge-conditions.schema.json`](../schemas/knowledge-conditions.schema.json); the matcher is `kasane.conditions`.

## Grammar

```text
condition  := { key: term, ... }          all entries must match (1..16 keys)
            | { "all_of": [condition...] } every child matches (1..16)
            | { "any_of": [condition...] } at least one child matches (1..16)
term       := scalar                      equality
            | { "in": [scalar...] }       set membership (1..32 unique)
scalar     := string (1..256) | integer | boolean
key        := [A-Za-z][A-Za-z0-9_.-]{0,63}   (not "all_of" / "any_of")
```

- `all_of` / `any_of` must be the sole key of their object. Nesting is at most 4 levels counting the leaf condition. This limit is enforced by the validator, not by the JSON schema alone.
- `applies_when` is empty (`null`, `{}` or `[]`, meaning unconditional) or one condition. `counterconditions` is empty or a list of at most 16 conditions. An empty condition inside a list or combinator is invalid, because it would match everything.
- Equality is type-strict: `true` does not equal `1`. Floats are rejected.

```json
{
  "applies_when": {"language": "python", "framework": {"in": ["django", "flask"]}},
  "counterconditions": [{"environment": {"in": ["prod", "staging"]}}]
}
```

## Matching against the request `context`

The retrieval request may carry a flat `context` of facts (see [`retrieval-contract.md`](retrieval-contract.md)). A term matches when the context has that key and its value equals the scalar, or is a member of the `in` set. If the context value is an array, the term matches when any element does.

- A key absent from the context never matches.
- `applies_when` therefore fails closed: without the needed context the record is not served.
- For `counterconditions`, "not matched" means the record is **not** suppressed. The matched record's counterconditions are still returned to the caller as `pitfalls` / `constraints` claims, so a counter-condition on a fact the caller did not state is visible rather than silent.

## Validation

`applies_when` / `counterconditions` are validated when a record is written (Vault create/update and agent proposals); a malformed condition is rejected (`InvalidConditionError`, or a contract violation for proposals). Records already stored with malformed conditions are excluded from retrieval.

## Diagnostic: counter-conditions on keys the caller did not send

Retrieval diagnostics (internal, never in the capsule) report `unsent_counter_condition_count` (counter-conditions of the selected records that name at least one context key absent from the request) and `unsent_counter_record_count` (selected records with at least one). `kasane-mcp` logs both (as `unsent_counter_condition_count=` and `unsent_counter_record_count=`) on the `kasane.mcp` logger per retrieval. They measure how often a counter-condition could not match for lack of context, to decide later whether to switch to an exclusion policy.

## Auditing and repairing stored records

`kasane-admin conditions-audit` lists every stored record whose `applies_when` / `counterconditions` violate the grammar (read-only; exit status 1 when any is found, `--json` for machine-readable output). Such records are excluded from retrieval.

An update to a candidate record validates conditions only when it **changes** them, so a malformed record can still have its body or tags edited. To repair it, update the record with valid conditions; supplying a malformed new condition is rejected. Lifecycle transitions are not affected.

## Performance

Measured on up to 10,000 records (half conditional): conditional retrieval is within 2x of the unconditional baseline, so no optimization was made. See [`evaluation/conditional-latency/README.md`](../evaluation/conditional-latency/README.md).
