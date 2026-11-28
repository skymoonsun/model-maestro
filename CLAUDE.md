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
- **Node'un `base_url`'ü tipine göre farklı anlam taşır; URL'yi yalnız `app/upstream_urls.py` kurar.** `openai`: sağlayıcının API KÖKÜ (`https://api.openai.com/v1`, `https://api.deepinfra.com/v1/openai`, çıplak `https://api.perplexity.ai`) — gateway'in `/v1`'inden sonraki yol eklenir. `vllm`: çıplak adrese tam `/v1/...` eklenir (eski davranış), adres zaten `/v1` ile bitiyorsa yalnız alt yol. Diğer tipler: `base_url + endpoint`. Mevcut `vllm` node'ları dönüştürülmedi; `openai` yanına eklendi. Elle `f"{base_url}{endpoint}"` yazma — sağlık kontrolü, model keşfi, senkron ve WAF yoklaması dahil her yer `compose_upstream_url` kullanır.
- **Tablo adı `nodes`** (eski `ollama_nodes`; sınıf adı hâlâ `OllamaNode`). Postgres FK/index'leri tabloyla birlikte taşır; eski constraint/sequence adları (`ollama_nodes_pkey`, `ollama_nodes_id_seq`) kozmetik olarak kalır.
- **Bir grubun üyesi başka bir grup olabilir.** Çözümleme alt gruba iner (`_resolve_selected`); üst bağlantının preferred node'ları bilinçli olarak yok sayılır, alt üyeninkiler geçerlidir. Döngü, üye eklenirken reddedilir (`would_create_cycle`) ve çözümlemede `_MAX_GROUP_NESTING_DEPTH` ile kesilir. Bilinen sınır: üst grubun yedeklemesi alt grubu TEK üye sayar — alt grubun diğer üyeleri ancak alt grubun stratejisi onları seçerse denenir.

- **Bir node'un sırları tek noktadan çözülür: `app/node_credentials.py`.** Node bir vault credential'ına bağlıysa (`nodes.credential_id` → `credentials`, Fernet ile şifreli) anahtar/AWS bilgisi/OAuth token'ı oradan gelir ve node'un kendi kolonları BOŞTUR; bağlı değilse eskisi gibi kendi kolonlarından okunur (hiçbir node taşınmadı). `resolve_node_secrets(node)` ham sırları, `routing_node_dict(node)` load balancer/proxy'nin gördüğü sözlüğü verir. Bearer kullanmayan servislerde (Anthropic: `x-api-key`) anahtar `auth_headers` olarak node başlıklarının üstüne biner ve `api_key` `None` döner — `bearer_key` / `headers_for` bunu kapsar. Sırlar yazma-yönlüdür: `/admin/credentials` hiçbir değeri geri döndürmez, yalnız `has_secret_fields`.
- **Servis kataloğu koddur, veri değil** (`app/ai_services.py`): servis → node tipi, varsayılan API kökü, credential alanları, kimlik biçimi. `nodes.service_key` isteğe bağlıdır; adı verilen servis node tipini belirler. Migration yalnız tek servise karşılık gelen tipleri doldurdu (`ollama`, `vllm`, `antigravity`, `bedrock`, `cursor`); `openai` node'u hangi sağlayıcı olduğu bilinemediği için boş bırakıldı. Bir credential, node'un servisine — servis yoksa node tipini konuşan bir servise — ait olmalıdır (`_check_credential_fits`).

- **Bir görünen ad (display name) birden çok mapping taşıyabilir** (`uq_model_mappings_display_real`; eski tekil `display_name` index'i kaldırıldı). Aynı model farklı node'larda farklı adla durur; her mapping ya globaldir (node'suz) ya da node'lara sabitlenmiştir. Çözüm `ModelMappingManager`'dadır: node'a sabitlenmiş mapping globali ezer (`get_real_model_name_for_node`), hiçbiri o node'u kapsamıyorsa görünen ad olduğu gibi gider; yönlendirme, hepsi sabitliyse node'ların birleşimiyle sınırlanır, bir tane bile global varsa sınırlanmaz (`get_restricted_node_ids`); node aranırken TÜM gerçek adlar sorulur (`get_all_real_names`). Belirsizlik yazarken reddedilir (`_raise_on_conflict`): bir görünen adın en çok BİR global mapping'i olur ve bir node yalnız bir mapping'inde geçer — yoksa node'un alacağı ad satır sırasına kalırdı. Mapping'in kimliği `display_name + real_name` çiftidir: POST aynı çifti günceller, farklı gerçek adla YENİ satır ekler; PUT gövdesinde `old_real_name`, DELETE'te `?real_name=` hangi satırın kastedildiğini söyler.

- **Ollama-native istemci OpenAI uyumlu node'dan hizmet alabilir** (`app/ollama_openai_bridge.py`). `openai`/`vllm` node'unda `/api/chat` ve `/api/embed(dings)` yoktur; URL `/v1/chat/completions` / `/v1/embeddings`'e gider (`NATIVE_TO_OPENAI_ENDPOINT`, `compose_upstream_url`), gövde OpenAI biçimine çevrilir (`options` → parametreler, `format` → `response_format`, `images` → içerik parçaları, tool çağrısı argümanları → JSON metni + id) ve yanıt geri çevrilir: akışsız `openai_completion_to_ollama`, akışta `OpenAIStreamToOllama` (SSE satırı girer, NDJSON çerçevesi çıkar). Çeviri DENEME başına kararlaştırılır (`is_bridged(endpoint, current_node_type)`): failover Ollama node'undan OpenAI node'una (ya da tersine) geçince çeviri kendiliğinden açılır/kapanır, çünkü `current_data` hep istemcinin gönderdiği native gövde olarak kalır ve yalnız `wire_data` çevrilir.

- **Mapping'i olmayan modelin de context length'i ve capabilities'i vardır.** Senkron sırasında `node_models.context_length` / `capabilities` doldurulur: OpenAI uyumlu node'da `/models` yanıtının alanından (`max_model_len`, `context_length`, `max_input_tokens`, `context_window`), Ollama'da eksik satırlar için `/api/show`'dan (`_backfill_ollama_metadata`). `ModelMappingManager` bunları bellekte tutar; arama sırası en özgülden genele: **mapping > node'un bildirdiği > bilinen model ailesi (`app/model_metadata.py`) > varsayılan**. Aynı model birden çok node'daysa context length'in EN KÜÇÜĞÜ alınır (değer `num_ctx` olarak upstream'e gider; fazla vaat runtime hatasıdır). Elle girilen değer (`PATCH /admin/models/{ad}/metadata`) satırı kilitler (`metadata_locked`); senkron kilitli satıra dokunmaz.

- **System prompt'un iki elemesi vardır: kapsam, sonra koşullar** (`app/services/prompt_conditions.py`, saf ve I/O'suz). `system_prompts.conditions` NULL ise prompt her zaman uygulanır (eski davranış). Koşul tek seviyeli gruplardır (`all`/`any`); kaynaklar `header`, `model`, `mapping`, `group`, `node`, `user`. **İçerik değişikliği sürüm üretir** (`prompt`, `scope_type`, `scope_value`, `description`, `conditions`), `is_active` ve `priority` üretmez; her sürüm `system_prompt_versions`'ta anlık görüntüdür ve en üstteki her zaman canlı haldir. Geri yükleme eski içeriği YENİ sürüm olarak yazar — geçmiş yalnız büyür.

- **`flow` bir grup stratejisidir: üyeyi bir graf seçer** (`model_groups.flow_config`). Üç katman: `app/flow_schema.py` (kaydederken doğrulama, saf), `app/flow_executor.py` (yürüyüş ve hata sonrası karar, saf; yalnız cooldown yardımcıları Redis'e gider), `app/flow_routing.py` (çalışan gateway'e bağlayan yapıştırıcı: isteğin sinyalleri, node metrikleri, cooldown'lar, yönlendirici türüne göre kenar seçimi). İlk seçim `ModelGroupManager.resolve_model_with_metadata`'da yapılır; isteğin akıştaki konumu gövdede `_flow_state` olarak taşınır. Hata sonrası `_flow_next_member` akışa sorar ve **akışın cevabı kesindir**: `GiveUp` ise grubun öncelik sırasına DÜŞÜLMEZ. Akış hiçbir kullanılabilir üyeye varamıyorsa (ilk seçimde) istek düşürülmez, öncelik sırasına dönülür ve `_flow_state` yazılmaz — o istekte yedeklemeyi de klasik sıra yapar.

- **Yönlendirme izi istek başına bir ContextVar'da toplanır** (`app/routing_trace.py`, deneme iziyle aynı desen): `proxy_request` sarmalayıcısı açar, akış ya da `auto` grubu `begin` ile sahiplenir, her karar `add` ile adım olur, istek bitince `finish` satırı arka planda `routing_traces`'e yazar. Hiçbir akış/auto grubunun dokunmadığı istek iz BIRAKMAZ. **`auto` stratejisi** (`app/auto_model.py`) akışın basit alternatifidir: sıralı kurallar üyeyi seçer, eşleşen yoksa öncelik sırası; iki sınırı (girdi tavanı 413, kullanıcı başına günlük istek 429) `_enforce_auto_limits` grup çözümlemesinden hemen SONRA, node seçilmeden önce uygular.

- **`content` ve `semantic` yönlendiriciler seçmeden önce bir modele sorar; çağrı SÜREÇ İÇİDİR** (`app/internal_calls.py` → `ollama_proxy.proxy_request`, kullanıcısız, akışsız). Kendi kendine HTTP isteği ve model uçlarında kabul edilen bir admin token'ı yoktur. `app/content_routing.py` saf mantıktır (son kullanıcı mesajı, sınıflandırıcı istemi, cevabı kategoriye eşleme, kosinüs); kategoriler ve sınıflandırıcı modeli GRUBA aittir (`model_groups.content_categories`, `router_model`), yönlendirici düğümü kendi `router_model`'ini / `semantic_threshold`'unu taşıyabilir. Model yalnız istek yönlendiriciye VARINCA ve istek başına BİR kez sorulur: yürüyüş senkron olduğu için `_NeedsLabel` ile durur, etiket alınır, yeniden yürünür (`flow_routing._walk`); etiket `_flow_state["labels"]`'ta kalır ve yedekleme aynı yönlendiriciden geçerse yeniden sorulmaz. Etiket yoksa (hata, süre aşımı, bilinmeyen ad) ya da kategorinin kenarı yoksa/tükendiyse kategorisiz kenar, o da yoksa ilk kenar alınır — istek düşürülmez.

### Gotcha'lar & Tuzaklar
<!-- Bilmeden düşülen hatalar, dikkat edilmesi gerekenler -->
- "Var mı yok mu" kontrollerinde `select(Model).where(...)` + `scalar_one_or_none()` kullanma — birden fazla satır `MultipleResultsFound` ile 500 üretir. `.limit(1)` ekle (regresyon: `tests/test_user_node_repository.py`).
- Upstream akışını `resp.aiter_bytes()` ile oku, `aiter_raw()` ile DEĞİL: raw, Content-Encoding'i açmaz; gzip'li SSE'de hiçbir satır ayrıştırılmaz ve istemci boş cevap görür (`tests/test_upstream_dispatch.py`).
- Specialized provider yolları (Bedrock/Cursor/Antigravity) generic yolun log noktasına varmadan döner; aktivite logu dönüşten ÖNCE yazılmalı (stream'de token'lar `_usage_from_sse_chunk` ile okunur).
- İstemci header'larını upstream'e `_client_headers_for_upstream` ile geçir; tarayıcı (Origin, Referer, Sec-*) ve ajan (`x-kilo-*`, `x-agent-*`) header'ları upstream WAF'larını tetikler.
- `config_manager.invalidate()` belleği TAZELEMEZ ve model-servis yolu `ensure_loaded()` çağırmaz; ayar değiştiren uçta ardından `load_all()` çağır (`tests/test_admin_config_reload.py` bunu denetler).
- **Bir node'u adresinden tanırken `==` kullanma, `same_base` kullan.** Döngüler node adresini istek URL'inden geri türetir (`_base_url_from_request_url`); API-kökü adreslerde türetilen değer sondaki sürüm parçasını kaybeder (`https://api.openai.com` ↔ kayıtlı `https://api.openai.com/v1`). Birebir karşılaştırma başarısız node'un dışlanmamasına (aynı node'un tekrar seçilmesine), metriklerin ve fail cache'in sessizce eşleşmemesine yol açar. `_select_node_url` dışlaması, node id çözümlemesi ve deneme izi adları bu yüzden normalize karşılaştırır.
- **Node değiştiren HER yol yeni node'un TİPİNİ ve BAŞLIKLARINI da almalı** (`current_node_type`, `current_headers`). Bağlantı hatası yolları bunları almıyordu: önceki node'un özel başlıkları (kimlik bilgisi olabilir) yeni node'a gidiyor, üye değişince tip de eski kalıyordu (`tests/test_openai_node_type.py`).
- `openai`/`vllm` ayrımı gerekmeyen yerde `node_type == 'vllm'` yazma; `is_openai_compatible(node_type)` kullan.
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
- **Migration'ları gerçek Postgres'te dene** (SQLite şemayı doğrulamaz): veri saklamayan geçici bir konteyner aç, `DATABASE_URL`'i ona çevirip `alembic upgrade head` çalıştır, eski şemaya veri koyup yükselt, `downgrade -1` / `upgrade head` gidiş-dönüşünü dene, sonra konteyneri kaldır. Portu elle seçme (makinede başka Postgres'ler dinliyor olabilir): `docker run -d --rm --name mm-migration-check -e POSTGRES_USER=test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=test --tmpfs /var/lib/postgresql/data -p 127.0.0.1::5432 postgres:15-alpine`, portu `docker port mm-migration-check 5432/tcp` ile oku. Dikkat: bazı kolonlar (`nodes.is_active` vb.) yalnız ORM seviyesinde varsayılan taşır; elle `INSERT` yazarken değer ver.
- Postgres olmadan gerçek SQL test etmek için `tests/_sqlite_session.py` (bellek içi SQLite + async adaptör); ARRAY/JSONB kolonlu tablolar için `ddl=` ile yedek tablo ver. Akış/gönderim yolunu sürmek için `httpx.MockTransport` + `proxy._get_http_client` yaması; akış yanıtını `stream=httpx.ByteStream(...)` ile kur (`content=` ile kurulan yanıt `aiter_raw` hatasını gizler).

- **Node'un sır kolonlarını (`node.api_key`, `aws_secret_key`, `aws_session_token`, `oauth_tokens`) doğrudan okuma**; `resolve_node_secrets` / `routing_node_dict` kullan. Credential'lı node'da o kolonlar boştur — doğrudan okuyan yol anahtarsız istek atar. `tests/test_node_credential_wiring.py` içindeki kaynak taraması bunu yakalar; izinli dosyalar köprünün kendisi, maskeleme, node admin API'si ve Google token'ının eski yazma yoludur.
- **`CredentialUnavailable` isteği düşürmemeli.** Credential kapatılmış (`is_active=False`) ya da sırrı çözülemiyorsa `resolve_node_secrets` bunu fırlatır; aday listesi kuran her yer o node'u atlayıp devam eder (tek bozuk credential tüm listeyi boşaltmasın), sağlık kontrolü node'u sağlıksız işaretler. Kendi kolonlarına geri düşmek YANLIŞ olur: bayat bir anahtarı sessizce kullanır.
- **Çözülmüş sırları süreç dışına düz metin yazma.** Redis'e giden node sözlükleri `seal_routing_nodes` / `unseal_routing_nodes` ile mühürlenir (okunamayan kayıt = cache miss). Sağlık kontrolü/senkron yenilenmiş WAF çerezini geri verdiğinde node'a `headers_to_persist` ile yaz: çağrı credential'ın kimlik başlıklarıyla yapıldı, onlar `nodes.headers`'a düz metin olarak sızmamalı. Node satırıyla sağlık kontrolü için `node_manager.health_check_node_row` kullan (ikisini de yapar).
- **Şifreleme anahtarı değişirse saklı credential'lar okunamaz.** Anahtar `CREDENTIAL_ENCRYPTION_KEY`'den, yoksa `JWT_SECRET_KEY`'den türetilir. Okunamayan credential API'de `readable: false` görünür ve sırrı yeniden gönderilerek kurtarılır (PATCH eskisiyle birleştirmeye çalışmaz).
- `OllamaNode.credential` ilişkisi `lazy="selectin"`dir: her node sorgusuyla yüklenir. `selectinload` eklemene gerek yok; oturum kapandıktan sonra da (`_get_active_node_by_base_url`) erişilebilir. Lazy'ye çevirme — async'te `MissingGreenlet` üretir.
- **Bilinen sınır: aynı `base_url`'e sahip iki node hâlâ birbirine karışır** (node id çözümü, metrikler, dışlama, Bedrock/Cursor/Antigravity yolunun node'u adresinden bulması). Vault aynı sağlayıcıya farklı anahtarlarla iki node açmayı kolaylaştırdı; genel HTTP yolu doğru anahtarı kullanır ama özel sağlayıcı yolu adresi eşleşen İLK node'un sırlarını alır. Aynı bölgede iki Bedrock hesabı bu yüzden desteklenmez.
- `tests/_sqlite_session.py` artık JSONB'yi SQLite JSON olarak derler: `nodes`, `node_models`, `audit_logs` doğrudan kurulabilir, admin uçları gerçek SQL'e karşı sürülebilir (`tests/test_admin_credentials.py`, `tests/test_node_admin_credentials.py`). ARRAY kolonlu tablolar için hâlâ `ddl=` gerekir.

- **`model_mapper._mappings` artık `görünen ad → [{real_name, node_ids}, ...]` listesidir**; dışarıdan okuma (`tests/test_model_mapping_for_node.py` kaynak taraması yakalar). Tek ad gerekiyorsa `get_real_model_name` (birincil: global olan, yoksa ilki), node belliyse `get_real_model_name_for_node`, hepsi için `get_all_real_names` / `all_real_names`. Testte durum kurmak için `_index_rows([...])` kullan.
- **Bir mapping'i yalnız görünen adıyla arama.** `get_by_display_name(display)` artık İLK satırı verir; belirli satır için gerçek adı da geç ya da `list_by_display_name` kullan. `select(ModelMapping).where(display_name == ...)` + `scalar_one_or_none()` ikinci mapping eklendiği anda 500 üretir (tohum betiği böyle kırılıyordu).
- Mapping yazan her işlem bellekteki tabloyu `_load_from_db()` ile baştan kurar; elle güncellemeye çalışma. Başarısız bir yeniden yükleme bellekteki mapping'leri SİLMEZ (eski hali kalır, sonraki `ensure_loaded` yeniden dener).
- **Bilinen sınır: OpenClaw (`app/openclaw.py`) ve Claude-native uç (`app/claude.py`) görünen adı proxy'ye girmeden ÖNCE `get_real_model_name` ile çevirir**; bu yüzden çoklu mapping'li bir adda yalnız birincil gerçek adın node'larını kullanırlar. `/v1/*` ve `/api/*` uçları adı proxy'ye görünen haliyle verir ve node başına doğru adı alır.

- **Köprülü akışta kapanış çerçevesi akış BİTİNCE gönderilir**, `finish_reason` görüldüğünde değil: sağlayıcı token sayısını bitiş parçasından SONRA yollar (`choices: []` + `usage`). `OpenAIStreamToOllama.finish()` akış sonunda mutlaka çağrılmalı — `[DONE]` göndermeyen ya da son satırı newline'sız bırakan sağlayıcılar var. Akış içinde gelen hata olayı `{"error": ...}` çerçevesi olur ve istek `_log_stream_failure` ile kaydedilir (akış 200 ile başladığı için başka kimse kaydetmez).
- **Köprü yalnız genel HTTP yolundadır.** Bedrock / Cursor / Antigravity `/api/chat`'i hâlâ karşılamaz (`_CHAT_COMPLETION_ENDPOINTS` native ucu içermez). Köprülü akışta Kimi/DeepSeek'in metne gömülü tool çağrısı ayrıştırması da çalışmaz (o kod `/v1` istemcisinin SSE dalındadır). `/api/generate` köprülenmez.
- **Varsayılan `max_tokens` eklemesi `options.num_predict`'i istemcinin sınırı sayar.** Yoksa eklenen varsayılan, köprünün `num_predict`'ten türeteceği `max_tokens`'ın önüne geçerdi. Negatif `num_predict` ("sınırsız") hiçbir şey göndermez; o durumda varsayılan yine eklenir.

- **Senkron "bir şey öğrenmediyse" metadata'yı SİLMEZ.** `NodeModelRepository.upsert` `context_length`/`capabilities`'i yalnız gerçek bir değer geldiğinde yazar; keşif çoğu turda `None` döndürür ve bu, önceki turun bulduğunu silmemeli. Node metadata'sı değişince `model_mapper.reload_node_metadata()` çağır (senkron ve elle ayar ucu çağırıyor) — yoksa istekler bellekteki eski değeri okur. Bu iki sözlük JSON önbellek dosyasına yazılmaz: veritabanı yokken boş kalır ve arama aile tablosuna/varsayılana düşer.
- **Mapping'siz modelin capabilities'i artık biliniyor olabilir**, dolayısıyla `_strip_images_from_messages` Ollama'nın `vision` bildirmediği mapping'siz modellerde görselleri ayıklar (önceden `None` = "bilmiyoruz, dokunma" idi). OpenAI uyumlu node'lar capabilities bildirmediği için orada davranış değişmedi.
- `/api/show` doldurması yalnız Ollama node'larında ve yalnız eksik satırlar için çalışır (eşzamanlılık 8, art arda 5 taşıma hatasında o tur node bırakılır; HTTP durum hatası modelin sorunudur, sayaca yazılmaz). İstekler node'un sırlarıyla (`upstream_auth_headers`) gider.
- `tests/_sqlite_session.py` ARRAY kolonlarını da taşır (JSON listesi olarak gidip gelir; dizi operatörü yok). `detect_types` açıldığı için sqlite3'ün kendi `date`/`timestamp` dönüştürücüleri metne sabitlendi — kaldırırsan SQLAlchemy metin beklediği yerde nesne alır.

- **`SystemPromptRepository.create/update` artık commit ETMEZ, flush eder**: sürüm anlık görüntüsü aynı transaction'a girsin diye. Çağıran commit etmeli (admin uçları ediyor); `delete` hâlâ commit eder. `(prompt_id, version)` tekildir; çakışma `IntegrityError` → 409.
- **Koşul gövdesinde `"conditions": null` ile alanın hiç gönderilmemesi FARKLIDIR**: null koşulları siler (ve sürüm üretir), gönderilmemesi dokunmaz. Uç bunu `model_fields_set` ile ayırır; yeni bir "null = sil" alanı eklersen aynı yolu kullan.
- **Başlık koşulları iki yoldan beslenir**: `/v1` uçlarında upstream'e de giden `client_headers`, native uçlarda (`/api/chat`, `/api/generate`) yalnız koşullar için taşınan `condition_headers` — bunlar ASLA upstream'e gitmez. Çerez ve kimlik başlıkları koşullara hiç verilmez (`_condition_headers`). `claude.py` ve `openclaw.py` başlık geçmez: orada başlık koşulu yalnız `not_exists` olarak tutar.
- Kaynak yoksa negatif operatörler de (`not_equals`, `not_contains`) FALSE döner; "yok" demek için `not_exists` vardır. Regex istek coroutine'inde senkron çalışır ve istemcinin kontrol ettiği değere uygulanır: aday değer 4096, desen 512 karakterle sınırlıdır — bu sınırları kaldırma.

- **Üç yedekleme yolu da akışa sormalı**: `_apply_model_group_fallback` ve iki döngüdeki satır içi bağlantı hatası blokları (bağlantı hatası akışa 503 olarak verilir). Dördüncü bir yol eklersen `_flow_next_member` çağır; `decided=True` ise `tried_models` korumasını UYGULAMA (akış az önce düşen üyeyi yeniden deneyebilir).
- **`_` ile başlayan gövde anahtarları gateway'in içinde kalır** (`_auth`, `_flow_state`, `_preferred_node_ids` ...). Genel HTTP yolu `wire_data` kurarken ayıklıyordu; Bedrock/Cursor/Antigravity yoluna gövde ham gidiyordu ve `_auth` ile kullanıcı adı sağlayıcıya sızacaktı — artık oraya da `_strip_internal_for_wire` ile veriliyor. Gövdeyi dışarı veren yeni bir yol eklersen aynısını yap.
- **İç içe gruplarda akış durumu EN DIŞTAKİ grubundur**: `pick_initial` `_flow_state` varken üzerine yazmaz, `next_step` durumun kendi grubuna ait olduğunu doğrular. İçteki akışlı grup ilk üyesini kendi akışıyla seçer ama yedeklemeyi dıştaki grup yönetir.
- Akış grubunda yedeklemeye uygun durum kodları = varsayılan küme + status kenarlarının adını andığı kodlar; kodsuz bir kenar her hatayı uygun yapar (`flow_routing.handles_status`). Self-loop'un beklemesi `FLOW_MAX_RETRY_DELAY_SEC` ile sınırlıdır — istek o sırada bekliyor.
- Node metrikleri yalnız `latency`/`load`/`error_rate` ölçütlü bir `score` yönlendirici varsa, cooldown'lar yalnız `cooldown_sec` tanımlı bir kenar varsa okunur; her akış isteğinde veritabanına/Redis'e gitme.

- **İzin kapandığı iki yer vardır ve ikisi de gerekir**: akışsız isteklerde `proxy_request` sarmalayıcısı (başarı ya da `HTTPException`), akışlı isteklerde `_log_user_activity` — sarmalayıcı `StreamingResponse` döndürdüğünde akış henüz çalışmamıştır. `finish` yalnız ilk çağrıda etkilidir. Kullanıcısız (username yok) akışlı istek `_log_user_activity`'ye uğramadığı için iz yazmaz.
- **`get_auto_limits` yükleme YAPMAZ, yüklü olanı okur.** `ensure_loaded()` veritabanına erişemezse `_groups`'u boşaltır; grup çözümlemesinden önce çağırmak, `_groups`'u elle kuran testleri (ve veritabanı kesintisinde çalışan gateway'i) bozuyordu. Çözümleme zaten grupları yükler; sınır denetimi onun ardından çalışır.
- **Günlük sayaçta TTL yok ve bu kasıtlı**: `volatile-*` tahliye politikasında TTL'li bir kota, bellek dolunca sessizce sıfırlanırdı. Dünün anahtarı elle silinir. Redis yoksa günlük sınır uygulanmaz (istek geçer).
- Hatalı `auto_rules` sessizce atılmaz, 422 ile reddedilir; admin kaydedilmemiş bir kuralı var sanmasın. Simülasyon ucu izi başlatır ama `finish` çağırmaz — bu yüzden hiçbir şey saklanmaz.

- **Gateway'in kendi çağrısını gövdedeki bir işaretle TANIMA; `internal_calls.inside_internal_call()` kullan.** Gövde istemcinindir (`/v1/chat/completions` ham JSON'u proxy'ye verir): gövdedeki bir bayrağı herkes gönderebilir. İç çağrı kendi görevinde (`asyncio.create_task`) koşar; böylece çağıranın istek durumu (deneme izi, yönlendirme izi, yedekleme kapısı) kopya üzerinde değişir ve asıl isteğinki bozulmaz. İç çağrının içinden yapılan iç çağrı reddedilir (sınıflandırıcısı yine sınıflandırıcıyla yönlenen bir grup sonsuz döngüye girerdi) — bu durumda istek "kategorisiz" yönlenir.
- **`proxy_request` girişte gövdedeki `_` ile başlayan TÜM anahtarları atar.** Önceden istemci `_preferred_node_ids` göndererek isteğini istediği node'a sabitleyebiliyor, `_flow_state` uydurabiliyordu (`tests/test_internal_body_keys.py`). Proxy'nin DIŞINDAN `_` anahtarıyla durum taşımaya çalışma: sarmalayıcı atar. İstek başına dışarıdan bir şey gerekiyorsa `proxy_request`'e parametre ekle.
- **Bir akış yürüyüşü yeniden yapılabilir; yönlendiricinin seçimi yürüyüş boyunca hatırlanır** (`_chooser` içindeki `decided`). Hafızayı kaldırırsan, önünde `round_robin`/`weighted` yönlendirici olan bir içerik yönlendiricisinde sıra iki kez ilerler ve istek başka dala gider. Yeni bir yönlendirici türü eklerken seçimi `pick`'e yaz, `choose` sarmalayıcısına dokunma.
- Admin system prompt'ları gateway'in kendi çağrısına UYGULANMAZ (sınıflandırıcıya sorulan soruyu değiştirirdi). İç çağrı kullanıcısızdır: aktivite loguna ve kullanıcı kotasına yazılmaz, ama node metrikleri ve (sınıflandırıcı bir akış/auto grubuysa) kendi yönlendirme izi yazılır. Sınıflandırıcının token maliyeti bu yüzden Request Logs'ta GÖRÜNMEZ; iz yalnız `classify` adımını (model, etiket, semantikte skor) taşır.
- İstek sınıflandırıcıyı bekler: bekleme `CONTENT_ROUTER_TIMEOUT_SEC` (varsayılan 8 sn) ile sınırlıdır. Kategori vektörleri süreç belleğinde tutulur (`_MAX_CACHED_VECTORS`, model + kategori metni başına); çok süreçli kurulumda her süreç kendi vektörlerini hesaplar. Simülasyon ucu içerik/semantik yönlendiricide modeli GERÇEKTEN çağırır.
- `routing_trace.add(kind, /, **alanlar)`: `kind` yalnız konumsaldır, çünkü `classify` adımı `kind` adlı bir alan taşır. Ayarları `get_settings()` ile oku; `app.config` bir `settings` nesnesi dışa vermez.
- Akış, kategoriler ve sınıflandırıcı modeli BİRLİKTE doğrulanır: üçünden biri değişince akış, güncellemeden SONRAKİ haline karşı denetlenir (bir kenarın kullandığı kategori silinemez, içerik yönlendiricisinin dayandığı model kaldırılamaz). Kategori adını değiştirmek için akışı ve kategorileri aynı istekte gönder.

### Çözülen Problemler
<!-- Bug fix'ler ve çözüm yaklaşımları — gelecekte referans için -->
- 2026-11: Hata ve güvenlik düzeltmeleri paketi — sabit-zamanlı admin karşılaştırması, deaktivasyonda token cache temizliği, node sır maskeleme + eski audit satırları için migration `e9a1c5d7b3f2`, üye-model isteğinde erişim kontrolü, log/istatistik doğruluğu, gzip akış, OAuth token kalıcılığı, Claude akış hataları.
- 2026-11: Routing altyapısı ve grup çekirdeği — deneme izi + hesap-seviyesi (kredi/kota, 402) failover, akış hata çerçeveleri + başarısız akış logu, deneme başına parametre uyarlama + Anthropic için varsayılan `max_tokens`, node metrik sayaçları, grup node havuzu, fail cache, vision'a duyarlı yedekleme + `is_vision_source`, iç içe gruplar. Migration'lar: `f2a8c4e6b1d3` → `a3b5c7d9e1f2` → `b4c6d8e0f2a1`.
- 2026-11: Grup isteğinin yanıtında grup adı; "Sync capabilities" eşzamanlı ve vazgeçme eşikli (ölü node artık model sayısı × timeout bekletmiyor); Antigravity sağlık kontrolü `v1internal` üzerinden.
- 2026-11: `ollama_nodes` → `nodes` (migration `c5d7e9f1a3b2`); `openai` node tipi ve ortak URL kompozisyonu; bağlantı hatası sonrası node/üye geçişinde eski node'un başlık ve tipinin taşınması düzeltildi. Tüm migration zinciri gerçek Postgres 15'te sıfırdan doğrulandı.

- 2026-11: Credential vault ve AI servis kataloğu — şifreli `credentials` tablosu, `nodes.service_key` / `nodes.credential_id` (migration `d6e8f0a2c4b3`), `/admin/credentials` (yazma-yönlü sırlar, sır değişince bağlı node'ların sağlık kontrolü, denetim kaydı), node sırlarının tek noktadan çözülmesi, Redis'te mühürlü node sözlükleri. Gerçek Postgres 15'te doğrulandı (veriyle yükseltme, gidiş-dönüş, asenkron ORM denemesi). Arayüzü yok: credential'lar şimdilik yalnız API'den yönetilir; credential'a OAuth ile doğrudan giriş uçları da eklenmedi (node'un Google girişi token'ı credential'a yazar).

- 2026-11: Bir görünen ada birden çok mapping (migration `e8f0a2c4b6d5`) — yönetici sınıfı çoklu kayda çevrildi, node başına ad çözümü, yazarken belirsizlik reddi, `old_real_name` / `?real_name=` sözleşmesi, mapping sayfası uyarlandı. Gerçek Postgres 15'te doğrulandı; geri alma, bir adın birden çok mapping'i varken çalışmayı reddeder (hangisini atacağını seçmez).

- 2026-11: Ollama-native ↔ OpenAI köprüsü — `/api/chat` ve embedding uçları `openai`/`vllm` node'larında çalışıyor (istek ve yanıt çevirisi, akış dahil; deneme başına karar). Gerçek bir sağlayıcıyla denenmedi; testler sahte upstream'e karşı iki failover döngüsünü sürüyor (`tests/test_native_chat_on_openai_nodes.py`).

- 2026-11: Mapping'siz model metadata'sı (migration `f0a2c4b6d8e7`) — `node_models`'te normalize context length/capabilities, keşifte ve Ollama `/api/show` ile doldurma, yöneticide arama sırası, bilinen aile tablosu, elle ayar ucu ve kilit. Tüm migration zinciri (44 adım) gerçek Postgres 15'te sıfırdan doğrulandı. Eksik bırakılanlar: gruplarda `is_context_source`, "sync capabilities" eyleminin mapping'siz satırları da tazelemesi, katalog arayüzü.

- 2026-11: System prompt koşulları ve sürüm geçmişi (migration `a2c4b6d8e0f9`) — koşul değerlendirici, servis ve proxy bağlantısı, native uçlarda koşul başlıkları, sürüm deposu, geçmiş/tekil sürüm/geri yükleme uçları. Migration var olan her prompt'un içeriğini sürüm 1 olarak kaydeder (ilk düzenleme özgün metni kaybettirmesin). Gerçek Postgres 15'te doğrulandı. Arayüzü yok: koşullar ve geçmiş şimdilik yalnız API'den.

- 2026-11: Akış (flow) tabanlı yönlendirme (migration `b4d6f8a0c2e1`) — şema ve doğrulama, yürütücü, `rule` / `score` / `weighted` / `canary` / `round_robin` yönlendiriciler, status kenarlarıyla yedekleme (yeniden deneme, bekleme, cooldown, varsayılan hedef), grup admin API'si, üyede `cost_per_1m`. Gerçek Postgres 15'te doğrulandı. Henüz yok: grafik editörü (akış şimdilik yalnız API'den JSON olarak girilir).

- 2026-11: Yönlendirme izi, simülasyon ve `auto` stratejisi (migration'lar `c6e8a0b2d4f3`, `d8f0b2c4e6a5`) — `routing_traces` tablosu ve saklama süresi, `GET .../routing-traces`, `POST .../simulate`, `auto_rules` + girdi tavanı + günlük istek sınırı. 48 adımlık migration zinciri gerçek Postgres 15'te sıfırdan doğrulandı.

- 2026-11: İçerik ve semantik yönlendirici düğümleri (migration `e0b2d4f6a8c7`) — süreç içi model çağrısı, sınıflandırıcı ve embedding eşlemesi, grup kategorileri + sınıflandırıcı modeli, yürüyüşte tembel ve istek başına tek sınıflandırma, izde `classify` adımı; ayrıca istemcinin gövdede iç (`_`) anahtar gönderebilmesi kapatıldı. 49 adımlık migration zinciri gerçek Postgres 15'te sıfırdan doğrulandı. Gerçek bir sınıflandırıcı/embedding modeliyle denenmedi (testler sahte modele karşı). Taşınmayanlar: zincirli bağımsız `content` stratejisi, hazır kategori şablonları.

### Performans Notları
<!-- Bottleneck'ler, optimizasyon fırsatları, benchmark'lar -->
