# 27. Only the exact same question is answered from the cache

**Problem.** An answer takes seconds and costs money, and customers ask the same things. But an old or wrong answer from a cache is worse than a slow one.

**Choice.** A key in Redis made of the question (without capitals, spaces and the question mark), the version of all articles, the prompt and the model. If any of them changes, the key changes and the old answer is not found any more; Redis deletes it after a day. Without Redis everything works, only slower.

**Rejected.** *Deleting entries when an article changes*: somebody has to know which answers used it, and one forgotten place serves old rules. *A semantic cache* (a similar question gets the stored answer): measured and refused. "Can I return it after 20 days?" and "after 40 days?" are more similar (0.97) than any pair with the same answer that we tried (at most 0.86).

**Cost.** One changed comma in one article makes all answers new. With 51 articles that hardly matters. Real traffic decides how often it hits; that is not known here.

**When I would choose otherwise.** A long, fixed prompt: the provider's prompt cache makes its input cheaper without any risk of a wrong answer. Ours is too short for it.
