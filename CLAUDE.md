# CLAUDE.md — Model Maestro

## Proje Hakkında
Unified LLM Gateway. Farklı provider'lardan (Ollama, OpenAI, vs.) gelen modelleri tek API altında birleştirir.
IDE'ler (Cursor, Antigravity, Claude Code) ve diğer araçların standart API formatları üzerinden çoklu LLM'lere erişmesini sağlar.

## Tech Stack
- **Python 3.10+**, FastAPI, Uvicorn
- **Database**: PostgreSQL (asyncpg + SQLAlchemy async)
- **Cache**: Redis
- **Auth**: JWT (PyJWT)
- **HTTP Client**: httpx (HTTP/2)
- **Migration**: Alembic

## Proje Yapısı
```
app/
  main.py           → FastAPI app, router'lar
  proxy.py          → Proxy logic, model routing
  config.py         → Pydantic settings
  auth.py           → JWT authentication
  models.py         → Pydantic models
  models_db.py      → SQLAlchemy models
  database.py       → DB connection
  redis.py          → Redis client
  load_balancer.py  → Node load balancing
  node_manager.py   → Node health/management
  user_manager.py   → User CRUD
  openclaw.py       → OpenClaw integration
  repositories/     → Data access layer
  services/         → Business logic
  seeds/            → DB seed data
frontend/           → Admin dashboard
```

## Conventions
- **Async everywhere** — tüm endpoint'ler async def
- **Repository pattern** — data access `repositories/` altında
- **Service layer** — business logic `services/` altında
- **Conventional commits**: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`
- **Type hints** zorunlu
- **Docstring'ler** public fonksiyonlarda

## Test
```bash
python -m pytest tests/ -v
```
Test yoksa `tests/` dizini oluştur, `conftest.py` ile fixtures yaz.
pytest + httpx AsyncClient kullan.

## Dikkat
- `.env` dosyasını commit'leme
- Database migration'ları Alembic ile
- Redis bağlantısı gerektiren test'lerde mock kullan
- Proxy endpoint'lerinde timeout handling kritik

---

## Living Knowledge
> Bu bölüm agent'lar tarafından güncellenir. Proje üzerinde çalışıldıkça öğrenilen bilgiler buraya eklenir.

### Mimari Kararlar
<!-- Neden X yerine Y seçildi? Pattern tercihler, design decision'lar -->
- **Node sırları API sınırında yazma-yönlüdür** (`app/node_redaction.py`). Node uçları `api_key`, AWS anahtarları, OAuth token'ları ve hassas header değerleri yerine sabit maske (`MASKED_VALUE`) + `*_set` bayrakları döner; güncellemede maske "değişmedi" demektir (`unmask_secret`, `restore_masked_headers`). Repository satırları (`get_nodes_with_models`) gerçek sırrı taşımaya DEVAM eder çünkü iç çağıranlar (ör. `admin_models`) node'a o anahtarla gider — maskeleme repository'de değil uç noktada yapılır. Yeni bir node ucu eklersen yanıtı `public_node_fields` / `redact_node_payload` ile kur; audit log'a yazılan değişiklik kümesini `redact_node_changes`'ten geçir.
- **"Grup isteği" = isteğin GRUP ADIYLA gelmesi** (`is_group_request = model_group_manager.is_group(original_model)`). Grubun üyesi olan bir modeli doğrudan istemek grup isteği DEĞİLDİR: kullanıcının node / node-model erişim kontrolünden geçer ve scoped node'lara düşmez. `original_group` ise üye isteğinde de doludur (failover ve system prompt kapsamı için). İkisini karıştırma.

### Gotcha'lar & Tuzaklar
<!-- Bilmeden düşülen hatalar, dikkat edilmesi gerekenler -->
- "Var mı yok mu" kontrollerinde `select(Model).where(...)` + `scalar_one_or_none()` kullanma — birden fazla satır `MultipleResultsFound` ile 500 üretir. `.limit(1)` ekle (regresyon: `tests/test_user_node_repository.py`).
- Upstream akışını `resp.aiter_bytes()` ile oku, `aiter_raw()` ile DEĞİL: raw, Content-Encoding'i açmaz; gzip'li SSE'de hiçbir satır ayrıştırılmaz ve istemci boş cevap görür (`tests/test_upstream_dispatch.py`).
- Specialized provider yolları (Bedrock/Cursor/Antigravity) generic yolun log noktasına varmadan döner; aktivite logu dönüşten ÖNCE yazılmalı (stream'de token'lar `_usage_from_sse_chunk` ile okunur).
- İstemci header'larını upstream'e `_client_headers_for_upstream` ile geçir; tarayıcı (Origin, Referer, Sec-*) ve ajan (`x-kilo-*`, `x-agent-*`) header'ları upstream WAF'larını tetikler.
- `config_manager.invalidate()` belleği TAZELEMEZ ve model-servis yolu `ensure_loaded()` çağırmaz; ayar değiştiren uçta ardından `load_all()` çağır (`tests/test_admin_config_reload.py` bunu denetler).
- `ErrorOnlyLogMiddleware` yalnız model trafiğini (`_is_llm_request`) aktivite loguna yazar; admin/docs hataları sunucu loguna düşer ama `unknown` model satırı üretmez.
- Postgres olmadan gerçek SQL test etmek için `tests/_sqlite_session.py` (bellek içi SQLite + async adaptör); ARRAY/JSONB kolonlu tablolar için `ddl=` ile yedek tablo ver. Akış/gönderim yolunu sürmek için `httpx.MockTransport` + `proxy._get_http_client` yaması; akış yanıtını `stream=httpx.ByteStream(...)` ile kur (`content=` ile kurulan yanıt `aiter_raw` hatasını gizler).

### Çözülen Problemler
<!-- Bug fix'ler ve çözüm yaklaşımları — gelecekte referans için -->
- 2026-11: Hata ve güvenlik düzeltmeleri paketi — sabit-zamanlı admin karşılaştırması, deaktivasyonda token cache temizliği, node sır maskeleme + eski audit satırları için migration `e9a1c5d7b3f2`, üye-model isteğinde erişim kontrolü, log/istatistik doğruluğu, gzip akış, OAuth token kalıcılığı, Claude akış hataları.

### Performans Notları
<!-- Bottleneck'ler, optimizasyon fırsatları, benchmark'lar -->
