-- bge-m3 輸出 1024 維；換模型時同步修改 vector(N)
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS housing_sources (
  id text PRIMARY KEY, title text, publisher text, type text,
  urls text[], fetch_status text, accessed date
);

CREATE TABLE IF NOT EXISTS housing_chunks (
  id text PRIMARY KEY,
  topic text NOT NULL,
  audience text[],
  title text NOT NULL,
  text text NOT NULL,
  keywords text[],
  legal_basis text[],
  source_ids text[],
  evidence_level char(1) NOT NULL,
  time_sensitivity text NOT NULL,
  note text,
  embedding vector(1024)
);

-- 口語問法的多向量，命中後指回 chunk
CREATE TABLE IF NOT EXISTS housing_queries (
  chunk_id text REFERENCES housing_chunks(id) ON DELETE CASCADE,
  query text, embedding vector(1024)
);

CREATE INDEX IF NOT EXISTS housing_chunks_emb ON housing_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS housing_queries_emb ON housing_queries USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS housing_chunks_topic ON housing_chunks(topic);
