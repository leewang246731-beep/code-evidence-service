#!/usr/bin/env node
// ============================================================================
//  Mock embedding server — OpenAI-compatible POST /embeddings
//
//  Purpose: run the whole evidence pipeline WITHOUT any real embedding API.
//  Vectors are deterministic 64-dim hash-based embeddings (bag-of-character-
//  bigrams), so identical text → identical vector, and similar Chinese/English
//  text shares bigrams → some real similarity signal. Good enough to smoke-test
//  indexing, ingestion, retrieval and relevance plumbing end to end.
//
//  Start:   node examples/mock-embedding-server.mjs     (port 19777, env MOCK_DIMS to change)
//  Config:  in daemon secrets.env set
//             GITNEXUS_EMBEDDING_URL=http://127.0.0.1:19777/v1
//             GITNEXUS_EMBEDDING_MODEL=mock-embed
//             GITNEXUS_EMBEDDING_API_KEY=mock
//             GITNEXUS_EMBEDDING_DIMS=64
//  (Mock vectors are NOT semantically meaningful like a real embedding model —
//   use a real endpoint for actual retrieval quality.)
// ============================================================================
import http from 'node:http';
import crypto from 'node:crypto';

const PORT = Number(process.env.MOCK_PORT || 19777);
const DIMS = Number(process.env.MOCK_DIMS || 64);

function embed(text, dims = DIMS) {
  const v = new Array(dims).fill(0);
  const t = String(text).toLowerCase().replace(/\s+/g, ' ');
  // char bigrams (works for CJK and latin) + word tokens
  const grams = [];
  for (let i = 0; i < t.length - 1; i++) grams.push(t.slice(i, i + 2));
  for (const w of t.split(' ')) if (w) grams.push('w:' + w);
  for (const g of grams) {
    const h = crypto.createHash('sha1').update(g).digest();
    const idx = ((h[0] << 8) | h[1]) % v.length;
    v[idx] += 1;
  }
  const norm = Math.sqrt(v.reduce((s, x) => s + x * x, 0)) || 1;
  return v.map((x) => x / norm);
}

const server = http.createServer((req, res) => {
  if (req.method === 'GET' && req.url === '/health') {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true, dims: DIMS }));
    return;
  }
  if (req.method !== 'POST' || !req.url.endsWith('/embeddings')) {
    res.writeHead(404, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ error: 'POST /v1/embeddings only' }));
    return;
  }
  let body = '';
  req.on('data', (c) => { body += c; if (body.length > 20e6) { res.writeHead(413, { 'content-type': 'application/json' }); res.end(JSON.stringify({ error: 'request body too large (20MB limit)' })); req.destroy(); return; } });
  req.on('end', () => {
    try {
      const parsed = JSON.parse(body || '{}');
      const inputs = Array.isArray(parsed.input) ? parsed.input : [String(parsed.input ?? '')];
      const dims = Number.isInteger(parsed.dimensions) && parsed.dimensions >= 1 && parsed.dimensions <= 65536 ? parsed.dimensions : DIMS;
      const data = inputs.map((text, index) => ({ object: 'embedding', index, embedding: embed(text, dims) }));
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ object: 'list', model: parsed.model || 'mock-embed', data, usage: { prompt_tokens: 0, total_tokens: 0 } }));
    } catch (e) {
      res.writeHead(400, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: e.message }));
    }
  });
});

server.on('error', (e) => { console.error('mock embedding server failed: ' + e.message + ' (port ' + PORT + ' in use? set MOCK_PORT)'); process.exit(1); });
server.listen(PORT, '127.0.0.1', () => console.log('mock embedding server on http://127.0.0.1:' + PORT + ' (dims=' + DIMS + '; float arrays only, encoding_format=base64 not supported)'));
