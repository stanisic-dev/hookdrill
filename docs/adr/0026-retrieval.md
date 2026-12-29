# 26. Articles are found by meaning, with pgvector in Postgres

**Problem.** Customers do not use the words of the help articles, and some write German or Serbian while the articles are English.

**Choice.** Each article becomes a vector of 384 numbers from a small multilingual model that runs on the CPU, without an account. Postgres stores the vectors (pgvector) and compares the question with all of them. The six closest articles go to the language model, which has to name its sources or say that it does not know. Numbers: [support/README.md](../../support/README.md).

**Rejected.** *Postgres full-text search*: nothing to install, but the right article was among the first six for only 68 % of the test questions, against 96 %. *Both, fused*: usually recommended, no better here, more code. It stays in the code for the comparison. *A vector database* (Qdrant, Pinecone): one more system for 51 rows. *Embeddings from an API*: better models, but a key, a cost, and every question leaves the machine. *All articles in every prompt*: 51 short articles would fit, and nothing could be missed. But every question would pay for all of them, and it ends when there are 5,000.

**Cost.** 220 MB for the model and about 30 ms per question. Exact words such as error codes are not the strength of this method. There is no index, because comparing 51 vectors is nothing. With tens of thousands an HNSW index is needed, which is fast but sometimes misses a neighbour.

**When I would choose otherwise.** Many product numbers and codes: both searches fused, measured again. Long documents: cut into pieces first.
