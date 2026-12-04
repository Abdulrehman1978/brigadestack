# Identifier queries

This fixture measures identifier tokenization and field weighting on 50
synthetic cards about Quillmote, a fictional ribbon and swatch workshop.
The 44 queries use the existing categories for separate measurements.

| Category | Queries | Compare in ranking changes |
| --- | --- | --- |
| `paraphrase` | Split snake case, camel case, and uppercase snake case environment variables. Component words appear on the gold card only inside the joined identifier. Some queries also carry task context. | Hit@5 and mean first-gold rank for identifier tokenization |
| `cross_tag` | A title or tag names the sought item. Longer work notes mention it in their bodies. | Mean first-gold rank for field weighting |
| `exact` | Joined identifiers and the literal and plain forms of flags and dotted names, plus error codes with context. | Hold the baseline values |
| `abbreviation` | Error codes queried by themselves. | Hold the baseline values |

This fixture gates nothing. Run it from a checkout with Brigade installed.

```bash
python -m brigade.memory_retrieval_eval \
  --fixture-root evals/memory-retrieval/identifiers --adapters current,bm25,substring,grep
```
