-- Provider prompt caching: input tokens the provider served from its cache (priced at the optional
-- cached_input_per_mtok, default the full input price) and tokens it wrote to the cache, both
-- part of input_tokens. 009 already created cached_input_tokens; the guard keeps this migration
-- correct on any database. NULL means the provider did not report the value (never zero).
-- Additive only.

ALTER TABLE inference_attempts ADD COLUMN IF NOT EXISTS cached_input_tokens integer;
ALTER TABLE inference_attempts ADD COLUMN IF NOT EXISTS cache_write_tokens integer;
