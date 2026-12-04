# Identifier queries

This fixture measures identifier tokenization and field weighting on 34
synthetic cards about Quillmote, a fictional ribbon and swatch workshop. Its
28 queries cover snake case, camel case, flags, environment variables, error
codes, dotted names, and title or tag matches. Joined forms serve as controls
for split forms. Longer workshop notes mention title or tag terms in their
bodies to give those queries competing results.

This fixture gates nothing. Run it from a checkout with Brigade installed.

```bash
python -m brigade.memory_retrieval_eval \
  --fixture-root evals/memory-retrieval/identifiers --adapters current,bm25,substring,grep
```
