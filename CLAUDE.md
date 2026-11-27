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
- **"Grup isteği" = isteğin GRUP ADIYLA gelmesi** (`is_group_request = model_group_manager.is_group(original_model)`). Grubun üyesi olan bir modeli doğrudan istemek grup isteği DEĞİLDİR: kullanıcının node / node-model erişim kontrolünden geçer ve scoped node'lara düşmez. `original_group` ise üye isteğinde de doludur (system prompt kapsamı ve fail cache için). İkisini karıştırma.
- **Grup yedeklemesi yalnız grup isteğinde çalışır** (`_group_fallback_ok_ctx`). Modeli adıyla isteyen istemci o modeli istemiştir; model bir grubun üyesi diye başka (çoğu zaman daha pahalı) bir üyeye sessizce düşürülmez. Node retry (aynı model, başka node) her zaman açıktır. Bağlantı hatası yolu `_apply_model_group_fallback`'ten GEÇMEZ, kendi satır içi yedeklemesini yapar — oraya da aynı kapı konuldu; üçüncü bir yedekleme yolu eklersen onu da kapıla.
- **`proxy_request` ince bir sarmalayıcıdır; yönlendirme `_proxy_request_inner`'dadır.** Sarmalayıcı istek boyu yaşayan durumu kurar (deneme izi, grup yedekleme bayrağı) ve nihai hataya denenen yolun özetini ekler. İstek başına durum gerektiren yeni şeyler buraya bağlanır.
- **Grup isteği grup adıyla yanıtlanır** (`response_model = original_group if is_group_request else None`). İstemci hangi üyenin seçildiğini görmez; Request Logs üyeyi göstermeye devam eder. Yanıtın `model` alanını yazan HER yol (akış parçaları, `_map_model_from_ollama(override_model=...)`, native Ollama gövdesi, specialized provider yanıtı ve akışı) bunu uygular — yeni bir yanıt yolu eklersen `response_model`'i de geçir (`tests/test_group_response_model.py`).
- **Bir grubun üyesi başka bir grup olabilir.** Çözümleme alt gruba iner (`_resolve_selected`); üst bağlantının preferred node'ları bilinçli olarak yok sayılır, alt üyeninkiler geçerlidir. Döngü, üye eklenirken reddedilir (`would_create_cycle`) ve çözümlemede `_MAX_GROUP_NESTING_DEPTH` ile kesilir. Bilinen sınır: üst grubun yedeklemesi alt grubu TEK üye sayar — alt grubun diğer üyeleri ancak alt grubun stratejisi onları seçerse denenir.

### Gotcha'lar & Tuzaklar
<!-- Bilmeden düşülen hatalar, dikkat edilmesi gerekenler -->
- "Var mı yok mu" kontrollerinde `select(Model).where(...)` + `scalar_one_or_none()` kullanma — birden fazla satır `MultipleResultsFound` ile 500 üretir. `.limit(1)` ekle (regresyon: `tests/test_user_node_repository.py`).
- Upstream akışını `resp.aiter_bytes()` ile oku, `aiter_raw()` ile DEĞİL: raw, Content-Encoding'i açmaz; gzip'li SSE'de hiçbir satır ayrıştırılmaz ve istemci boş cevap görür (`tests/test_upstream_dispatch.py`).
- Specialized provider yolları (Bedrock/Cursor/Antigravity) generic yolun log noktasına varmadan döner; aktivite logu dönüşten ÖNCE yazılmalı (stream'de token'lar `_usage_from_sse_chunk` ile okunur).
- İstemci header'larını upstream'e `_client_headers_for_upstream` ile geçir; tarayıcı (Origin, Referer, Sec-*) ve ajan (`x-kilo-*`, `x-agent-*`) header'ları upstream WAF'larını tetikler.
- `config_manager.invalidate()` belleği TAZELEMEZ ve model-servis yolu `ensure_loaded()` çağırmaz; ayar değiştiren uçta ardından `load_all()` çağır (`tests/test_admin_config_reload.py` bunu denetler).
- **Tele giden gövde `wire_data`'dır, `current_data` değil.** Her denemede `_strip_internal_for_wire` + `_strip_node_specific_params` ile o node'a uyarlanır; `current_data` eksiksiz kalır ki sonraki deneme (başka node tipi) ondan uyarlansın. `current_data`'yı yerinde kırpma.
- **Terminal akış hatasını `_stream_error_frames` ile çerçevele**, ardından `_log_stream_failure` çağır. `/api/*` istemcileri NDJSON okur; elle yazılmış bir SSE hata çerçevesi orada sessizce atılır ve kullanıcı boş cevap görür. Akış 200 ile başladığı için hatayı başka hiçbir katman loglamaz.
- **Node metriği (`_record_node_metric_bg`)**: başarısız HER denemeyi `_short_upstream_error`'ın hemen ardından, retry kararından ÖNCE `ok=False` ile yaz; yoksa failover'ın kurtardığı hatalar hiç sayılmaz ve node'un hata oranı kusursuz görünür. Yeni bir hata/başarı yolu eklersen kaydı da ekle (`tests/test_node_metrics.py`).
- **Fail cache anahtarı üyenin GÖRÜNEN adıdır** (`_fail_cache_member`: routing snapshot'taki ad). Gövdedeki `model` node'a özgü gerçek ad olabilir; okuma ve yazma aynı adı kullanmazsa kayıtlar hiç eşleşmez.
- `_select_node_url` tüm adaylar dışlanınca varsayılan URL'e (`OLLAMA_BASE_URL`) düşer. Dışlamayı yalnız TERCİH olarak kullanan çağıran (fail cache'in ilk seçimi) `default_url_fallback=False` geçmeli ve boş dönerse dışlamasız yeniden denemeli.
- **Bir AsyncSession'ı eşzamanlı kullanma.** Paralel iş gerekiyorsa DB aramalarını önce sırayla yap, yalnız upstream çağrılarını `asyncio.gather` + semafor ile paralelleştir, sonuçları yine sırayla uygula (`sync_all_capabilities` örneği). Cevap vermeyen node'dan birkaç taşıma hatası sonra vazgeç; HTTP durum hatası modelin sorunudur, node'a yazılmaz.
- Bir node'un sağlığını, trafiğinin gittiği uçla ölç (Antigravity: `v1internal`, `userinfo` değil) ve kontrolün kendi süre sınırı olsun — paylaşılan istemcinin üretim timeout'u (dakikalar) sağlık kontrolünü asılı bırakır.
- `getattr(mock, "alan", False)` bir `MagicMock` üyede truthy döner; üye bayraklarını (`is_vision_source`) `is True` ile sına.
- `ModelGroupMemberRequest` hem ekleme hem güncelleme gövdesidir: yeni bir üye bayrağını `Optional[bool] = None` tanımla, yoksa bayrağı bilmeyen bir istemcinin (eski arayüz) her düzenlemesi onu sıfırlar.
- `ErrorOnlyLogMiddleware` yalnız model trafiğini (`_is_llm_request`) aktivite loguna yazar; admin/docs hataları sunucu loguna düşer ama `unknown` model satırı üretmez.
- Postgres olmadan gerçek SQL test etmek için `tests/_sqlite_session.py` (bellek içi SQLite + async adaptör); ARRAY/JSONB kolonlu tablolar için `ddl=` ile yedek tablo ver. Akış/gönderim yolunu sürmek için `httpx.MockTransport` + `proxy._get_http_client` yaması; akış yanıtını `stream=httpx.ByteStream(...)` ile kur (`content=` ile kurulan yanıt `aiter_raw` hatasını gizler).

### Çözülen Problemler
<!-- Bug fix'ler ve çözüm yaklaşımları — gelecekte referans için -->
- 2026-11: Hata ve güvenlik düzeltmeleri paketi — sabit-zamanlı admin karşılaştırması, deaktivasyonda token cache temizliği, node sır maskeleme + eski audit satırları için migration `e9a1c5d7b3f2`, üye-model isteğinde erişim kontrolü, log/istatistik doğruluğu, gzip akış, OAuth token kalıcılığı, Claude akış hataları.
- 2026-11: Routing altyapısı ve grup çekirdeği — deneme izi + hesap-seviyesi (kredi/kota, 402) failover, akış hata çerçeveleri + başarısız akış logu, deneme başına parametre uyarlama + Anthropic için varsayılan `max_tokens`, node metrik sayaçları, grup node havuzu, fail cache, vision'a duyarlı yedekleme + `is_vision_source`, iç içe gruplar. Migration'lar: `f2a8c4e6b1d3` → `a3b5c7d9e1f2` → `b4c6d8e0f2a1`.
- 2026-11: Grup isteğinin yanıtında grup adı; "Sync capabilities" eşzamanlı ve vazgeçme eşikli (ölü node artık model sayısı × timeout bekletmiyor); Antigravity sağlık kontrolü `v1internal` üzerinden.

### Performans Notları
<!-- Bottleneck'ler, optimizasyon fırsatları, benchmark'lar -->
