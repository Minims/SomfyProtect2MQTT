# État des lieux et Plan d'action — WebRTC, HLS et cycle de vie WebSocket (#274, #302, #305)

> **Historique — remplacé pour l’implémentation.** Lire le [plan revu et les critères de clôture](2026-12-06-webrtc-websocket-reviewed-implementation-plan.md). Cette première analyse contient des hypothèses et propositions corrigées dans cette révision, notamment sur OAuth, les réponses tardives et la séquence HLS.

**Date :** 2026-12-06
**Dépôt :** `Minims/SomfyProtect2MQTT`
**Base de référence code :** branche locale `dev` au commit `08f5630` (1 commit devant `origin/dev`, **non poussé** ; `master` est à `2026.12.2` + merge PR `#304`).
**Statut du document :** Analyse seule (aucune modification du code de production appliquée au-delà de `08f5630`). Rédigé pour revue par d'autres agents avant implémentation.

---

## 1. État des lieux Git, PRs & Releases

| Élément | État actuel | Détail / Action |
|---|---|---|
| `master` (`origin/master`) | À jour + PR `#304` mergée | Release `2026.12.2` publiée (`133e3a0` via PR `#303`). PR `#304` (`chore(deps): update dependency astral-sh/uv to v0.13.13`) avait 2/2 checks `Python tests` verts et a été mergée par squash (branche distante supprimée). |
| PR `#306` | **Ouverte, CI rouge (non mergée)** | `chore(deps): update dependency black to v26.12.0` : Renovate a mis à jour `pyproject.toml` et `uv.lock`, mais pas `somfyProtect2Mqtt/requirements/dev.txt`. Le check `Verify exported requirements` échoue (`-black==26.10.1` / `+black==26.12.0`). Nécessite `uv export --no-hashes --only-group dev --output-file somfyProtect2Mqtt/requirements/dev.txt` avant merge. |
| `dev` locale (`08f5630`) | **1 commit en avance sur `origin/dev` (non poussé)** | `fix(webrtc): wait for video SSRC on PLI and gate retry reset (#302)`. Contient les 2 ajustements suggérés dans `#302#issuecomment-7420684663`, validés par 190 tests `pytest`, `black`, `isort`, `pylint` (`9.95/10`). |

### Revue de l'existant dans `08f5630` (non encore publié)
- **`_request_keyframe`** ([webrtc_handler.py#L766-L795](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L766-L795)) : attend jusqu'à `PLI_WAIT_SECONDS = 5.0` (poll `0.2s`) que `receiver.getSynchronizationSources()` contienne un SSRC vidéo avant d'appeler `_send_rtcp_pli(source.source)`, lancé en tâche suivie dans `active_tasks` lors du passage à `connectionState == "connected"`.
  - **Vérifié dans `aiortc==1.17.2`** : `getSynchronizationSources()` lit `__active_ssrc`, rempli uniquement après réception d'au moins 1 paquet RTP routé vers ce `receiver`. Le wait de 5s corrige bien la race où `connected` arrive avant le premier paquet RTP.
  - **Limites restantes** : pas de fallback sur `a=ssrc:` du SDP distant si 0 paquet RTP vidéo n'arrive ; envoi unique (si la rafale IDR initiale perd un paquet, aucune relance PLI) ; inclut d'éventuels SSRC RTX dans `__active_ssrc`.
- **Gate `had_video` pour le reset du compteur de retry** ([websocket/__init__.py#L446-L448](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L446-L448)) : réinitialise `_webrtc_reconnect_attempts` uniquement si `had_video and started is not None and time.monotonic() - started >= WEBRTC_STABLE_SECONDS` (`60`).
  - **Régression critique révélée par `#274`** : voir §2.1 ci-dessous (`WEBRTC_STABLE_SECONDS = 60` vs sessions saines de `59.3s–59.8s`).
  - **Mineur** : `_notify_video_received(device_id)` ([webrtc_handler.py#L757-L764](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L757-L764)) lit `self.device_sessions.get(device_id)` dynamiquement plutôt que de lier explicitement `session_id` au muxer.

---

## 2. Analyse technique des issues et bugs identifiés

Note méthodologique : revue croisée effectuée par analyse statique complète du dépôt, inspection des dépendances installées (`aiortc==1.17.2`, `aioice==0.15.1`, `websocket-client==1.9.2`) et seconde passe indépendante via sous-agent de revue (`inherit` ; les modèles `pro` et `flash` ayant retourné HTTP 429 `RESOURCE_EXHAUSTED`, et aucun CLI local `claude`/`codex`/`gemini`/`ollama` n'étant installé).

### 2.1 Issue `#274` — Commentaire `#issuecomment-7424572953` (`momol001`, Somfy Outdoor Camera 2)

Bien que ce test ait été effectué sur `2026.12.0` (où `e6eda70` n'était pas encore présent, d'où la mort probable sur un incident ponctuel de reconnexion ou expiration), l'analyse du code **actuel** (`2026.12.2` et `dev` `08f5630`) révèle **5 bugs concrets** qui expliquent chaque symptôme observé :

1. **[CRITIQUE] `WEBRTC_STABLE_SECONDS = 60` casse la reconnexion sur les sessions saines de ~59.5s (`clientTimeout`)**
   - **Code :** [websocket/__init__.py#L47](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L47), [#L446-L448](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L446-L448), [#L516](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L516).
   - **Mécanisme :** Sur Outdoor Camera 2, les sessions saines de `momol001` durent `59.318s` à `59.846s` (`18:01:48.273 -> 18:02:48.119`, `18:02:59.865 -> 18:03:59.183`) avant `WEBRTC HangUp: clientTimeout`. Comme `started` est horodaté à la réception de `video.webrtc.session` (légèrement après le démarrage du timer côté caméra/serveur), `time.monotonic() - started` est **strictement inférieur à `60.0s`**.
   - **Impact :** Même avec `had_video=True` dans `08f5630`, chaque session saine échoue au seuil `>= 60`, n'efface jamais `_webrtc_reconnect_attempts`, et le flux **meurt définitivement au bout de 3 sessions (~3 minutes)** (`attempt >= 3` dans `_reconnect_webrtc_stream`).

2. **[MAJEUR] Absence de `video.webrtc.keep_alive` proactif côté client**
   - **Code :** [websocket/__init__.py#L477-L495](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L477-L495).
   - **Mécanisme :** `_video_webrtc_keep_alive` répond passivement uniquement si le serveur envoie `video.webrtc.keep_alive`. Aucune boucle périodique n'envoie de `video.webrtc.keep_alive` pendant une session active.
   - **Séparation code / Somfy :** Le motif de fermeture côté Somfy est littéralement `clientTimeout` à ~60s. Vérifier (ou tester sous garde-fou) si l'envoi périodique de `video.webrtc.keep_alive` (ex. toutes les 25–30s) maintient la session ouverte au-delà de 60s.

3. **[MAJEUR] Trous de fiabilité dans `_reconnect_webrtc_stream` / `_video_webrtc_hang_up`**
   - **Code :** [websocket/__init__.py#L200-L206](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L200-L206), [#L433](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L433), [#L453-L475](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L453-L475).
   - **Mécanisme :**
     - `_reconnect_webrtc_stream` envoie `video.webrtc.start` puis se termine aussitôt sans watchdog. Si Somfy ne renvoie jamais `video.webrtc.session`/`offer`, la reconnexion s'arrête silencieusement sans consommer ni poursuivre les tentatives.
     - Si le serveur renvoie `video.webrtc.hang_up` pour un `session_id` présent uniquement dans `_requested_webrtc_sessions` (avant `video.webrtc.session`), la ligne 433 (`session_id not in self._owned_webrtc_sessions`) l'ignore totalement et laisse l'entrée fuiter dans `_webrtc_session_context`.
     - `_log_message_processing_error` ne capture que `(RuntimeError, ValueError)` (une `WebSocketConnectionClosedException` ou `OSError` dans `on_message` n'est pas loguée explicitement) et la tâche créée par `_schedule_webrtc_reconnect` n'a aucun `done_callback`.

4. **[MAJEUR] Playlist HLS figée servie en `200 OK` indéfiniment après arrêt définitif du flux + serveur HTTP non thread-safe**
   - **Code :** [webrtc_handler.py#L139-L155](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L139-L155), [#L171-L174](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L171-L174), [#L935-L941](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L935-L941).
   - **Mécanisme :** `_reset_hls_muxer` conserve volontairement `self.hls_segments[device_id]` intact pour couvrir les reconnexions courtes. Mais lorsque la reconnexion s'arrête (`attempt >= 3`, `stop_webrtc_stream`, timeout), rien n'invalide ni n'expire cette playlist. Résultat : `HLSHandler._do_get` continue de répondre `200 OK` avec les mêmes 8 segments figés 10+ minutes plus tard (VLC/go2rtc ne reçoivent jamais `503` ni `#EXT-X-ENDLIST`).
   - **Concurrence :** `ReusableHTTPServer` hérite de `HTTPServer` (monothread, bloquant sur `wfile.write`) et lit `handler.hls_segments` sans verrou pendant que `loop_thread` le modifie/supprime.

5. **[MINEUR/MOYEN] Discontinuités MPEG-TS, segments sans vidéo et avertissement `No PCR received`**
   - **Code :** [webrtc_handler.py#L1204-L1247](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L1204-L1247), [#L1267](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L1267), [#L1450-L1461](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L1450-L1461), [#L1506-L1521](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L1506-L1521).
   - **Mécanisme :**
     - Chaque segment de 1s ouvre un nouveau conteneur `av.open(..., "w", format="mpegts")` : les Continuity Counters (PID 256 vidéo / PID 257 audio / PAT / PMT) repartent à `0` à chaque segment → logs VLC `TS discontinuity (received 0, expected 14)`.
     - À chaque reconnexion WebRTC, `video_pts`/`audio_pts` repartent à `0` alors que `segment_index` reste continu, sans balise `#EXT-X-DISCONTINUITY` dans la playlist (pourtant marquée `#EXT-X-INDEPENDENT-SEGMENTS`).
     - `_close_hls_segment` ajoute tout `.ts` non vide à la playlist **même quand `muxer["frame_count"] == 0`** (audio seul sans paquet vidéo sur le PID 256 porteur de PCR) → alerte VLC `No PCR received for program 1, set up workaround using pid 257`.
     - De plus, `video_pts` utilise l'horloge murale (`monotonic()`) tandis que `audio_pts` incrémente par échantillons depuis `0` (dérive possible), et `video_queue` perd `received_at` lors du peek à la ligne 1284/1305.

---

### 2.2 Issue `#302` — Commentaires `#issuecomment-7420684663` & `#issuecomment-7434447026` (`Stylewarz3`)

#### A. Bugs de cycle de vie / timeout associés dans `WebRTCHandler`
1. **[MAJEUR] Timeout ICE 20s fuit la session et le muxer** ([webrtc_handler.py#L622-L626](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L622-L626))
   `check_ice_connection_state` appelle `await pc.close()` au lieu de `await self.close_session(session_id)`. `peer_connections`, `device_sessions`, `hls_muxers` (tâches + dossier temp), `turn_configs` et `SomfyProtectWebsocket._webrtc_current_sessions` restent en place (`pc.close()` met l'état à `"closed"`, pas `"failed"`).
2. **[MAJEUR] Timeout vidéo HLS 30s désynchronisé du WebSocket** ([webrtc_handler.py#L1133-L1141](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L1133-L1141))
   Quand `HLS_TRACK_WAIT_SECONDS` expire, `WebRTCHandler` ferme sa session locale (`close_session`) **sans** notifier `SomfyProtectWebsocket` ni envoyer `video.webrtc.hang_up` au serveur. Tant que le serveur ne raccroche pas de son côté, `device_id` reste bloqué dans `_webrtc_current_sessions` (empêchant toute reconnexion).
3. **[MINEUR] Code mort `@pc.on("icecandidate")`** ([webrtc_handler.py#L487-L493](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L487-L493))
   Dans `aiortc==1.17.2`, `RTCPeerConnection` n'émet jamais `"icecandidate"` (et `setLocalDescription` attend déjà `__gather()`). Les candidats sont en réalité envoyés uniquement par `_send_answer_and_candidates`.

#### B. Échec persistant en FHD (`#issuecomment-7434447026`)
- **Faits observés par `Stylewarz3` :** sur `2026.12.2`, même en mode TURN-only (HD OK à 1280×720, FHD = 1 259 paquets audio RTP et **0 paquet vidéo RTP** ; ou globalement ~9k paquets audio et 0–48 paquets vidéo sans SPS/PPS/IDR), malgré overrides SDP H264 Level 4.0 / Main Profile, paramètres RTCP FB et REMB 2 Mbps.
- **Séparation Code / Somfy :**
  - Le transport (ICE, DTLS, SRTP, TURN) et le décodeur/muxer HLS sont **hors de cause** pour les sessions à 0–48 paquets vidéo sans SPS/PPS.
  - Il s'agit très majoritairement d'un comportement **caméra/signaling propriétaire Somfy en FHD** (refus d'initialisation de l'encodeur WebRTC FHD, paramètre propriétaire attendu dans le SDP/signaling ou débit/résolution réel envoyé à l'app officielle encore à capturer).
  - **Côté notre code, ce qui reste améliorable pour ne pas aggraver le cas limite (rafales partielles de <48 paquets) :**
    - Fallback PLI sur le SSRC vidéo annoncé dans le SDP distant si `getSynchronizationSources()` reste vide, et relances PLI bornées (ex. toutes les 1–2s tant qu'aucune frame vidéo n'est décodée) au lieu d'un seul PLI.
    - Instrumentation diagnostique activable (logs SDP offre/réponse FHD vs HD, `pc.getStats()` RTP entrants / NACK / PLI émis).

---

### 2.3 Issue `#305` — Échec ICE après plusieurs heures d'uptime (`Stylewarz3`, `2026.12.2`)

#### Ce que prouve l'ablation contrôlée de `Stylewarz3`
Sur les 3 caméras en HD : offre/réponse SDP + gathering ICE + découverte STUN + 30–36 checks ICE sortants fonctionnent, **0 check/réponse ICE entrant n'arrive**, le serveur coupe à ~20s, sans fuite de FD/socket, avec WebSocket reporté connecté (`Ping/Pong` OK) et app officielle fonctionnelle au même instant. L'échec survient aussi **sans déconnexion WS ni erreur token préalable**.
- Vider les dicts WebRTC locaux → **Échec**
- Recréer `WebRTCHandler` (nouveau `RTCPeerConnection`, nouveaux sockets UDP, TURN, HLS) → **Échec**
- Recréer `SomfyProtectWebsocket` + sa boucle `asyncio` (sans redémarrer Python ni MQTT) → **Succès immédiat (~3.4s)**

Comme la boucle `asyncio` existante exécute sans blocage la découverte STUN UDP, les 30–36 checks sortants et le timer de 20s, **le blocage ne vient pas de la pile UDP/`aioice` locale**, mais de la **connexion WebSocket elle-même (et/ou de son état d'authentification/session côté Somfy)** qui n'achemine plus `video.webrtc.answer` / `video.webrtc.candidate` jusqu'à la caméra.

#### Bugs concrets identifiés dans `SomfyProtectWebsocket`

1. **[CRITIQUE] Token OAuth figé à l'initialisation dans l'URL WebSocket — jamais renouvelé sur connexion longue durée**
   - **Code :** [websocket/__init__.py#L106-L116](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L106-L116), [#L310-L313](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L310-L313), [constants.py#L10](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/constants.py#L10).
   - **Mécanisme :** L'access token JWT est intégré une fois pour toutes dans `f"{WEBSOCKET}{self.token.get('access_token')}"`. Pendant que la boucle API (`SomfyProtect2Mqtt`) rafraîchit le JWT toutes les ~1h via `SomfyProtectSso`, la WebSocket reste connectée des heures sans jamais se renouveler : `WEBSOCKET_IDLE_CLOSE_SECONDS = 1800` ne se déclenche que si **aucun** message n'arrive pendant 30 minutes (impossible sur un site actif recevant `snapshotready`, `device.status`, etc.).
   - **Hypothèse principale :** Après expiration du JWT initial (ou expiration/dégradation d'une session côté passerelle `websocket.myfox.io`), le socket reste ouvert (Ping/Pong et certains événements descendants passent, y compris `video.webrtc.offer`), mais le backend Somfy cesse silencieusement (sans forcément émettre `websocket.error.token`) de router `video.webrtc.answer` / `video.webrtc.candidate` vers la caméra. La caméra n'ayant ni l'answer ni les candidats ne lance jamais aucun check ICE vers nous. Recréer `SomfyProtectWebsocket` appelle `_load_token()` (token frais) et ouvre une session WS neuve → reprise immédiate.

2. **[CRITIQUE] `reconnect=WEBSOCKET_RECONNECT` (`5`) dans `WebSocketApp.run_forever()` court-circuite le rafraîchissement de token et masque les erreurs**
   - **Code :** [websocket/__init__.py#L211-L217](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L211-L217), [#L322-L329](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L322-L329), [main.py#L64-L78](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/main.py#L64-L78), [#L157-L176](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/main.py#L157-L176).
   - **Vérifié dans `websocket-client==1.9.2`** (`run_forever` / `handleDisconnect`) :
     - Quand `reconnect > 0`, `websocket-client` se reconnecte **en interne** avec **la même `self.url` périmée** (token expiré d'il y a plusieurs heures) au lieu de sortir de `run_forever()` pour que `main.py` réinstancie `SomfyProtectWebsocket` avec `_load_token()`.
     - De plus, `handleDisconnect(e, bool(reconnect))` **n'appelle pas `on_error` quand `reconnect > 0`** (`if not reconnecting:`) et n'appelle pas `on_close` — une déconnexion/reconnexion silencieuse n'apparaît donc pas dans les logs !
     - Même sur `"websocket.error.token"`, si une race survient pendant une reconnexion interne, `self._websocket.url` n'est jamais mise à jour.

3. **[MAJEUR] Concurrence / thread-safety dans `SomfyProtectWebsocket`**
   - **Code :** [websocket/__init__.py#L287-L301](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L287-L301), [#L1011-L1017](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L1011-L1017).
   - **Mécanisme :**
     - `stop_webrtc_stream` est appelé depuis le thread `paho-mqtt` ([business/mqtt.py#L248](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/business/mqtt.py#L248)) et mute directement des dicts/sets partagés avec `self.loop_thread` et appelle `task.cancel()` entre threads sans `self.loop.call_soon_threadsafe(...)` (ni ne nettoie `_requested_webrtc_sessions`).
     - `send_websocket_message` teste `self._websocket.sock.connected` puis appelle `self._websocket.send(...)` sans verrou ni gestion d'exception `WebSocketException`/`AttributeError` si `sock` repasse à `None` concurremment (et en cas d'échec silencieux ou d'exception dans une coroutine sans callback adapté, l'offre reste sans réponse).

---

## 3. Plan d'action priorisé (pour revue)

> **Principe directeur :** Corriger d'abord les causes racines prouvées dans le code (`P0`/`P1`), valider par tests unitaires + tests terrain, puis évaluer si le filet de sécurité auto-recyclage WS de `#305` reste nécessaire.

### Phase P0 — Fiabilité vitale du cycle de vie WebSocket & Token (`#305`)
1. **Déléguer la reconnexion WS à `main.py` avec token frais :**
   - Passer `reconnect=0` à `self._websocket.run_forever(...)` ([websocket/__init__.py#L215](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/websocket/__init__.py#L215)) pour qu'à toute coupure, `run_forever` journalise `on_error`/`on_close`, sorte proprement, et que `somfy_protect_wss_loop` recrée `SomfyProtectWebsocket` avec `_load_token()` (rafraîchissement automatique si expiré) après le délai `WEBSOCKET_RECONNECT` déjà géré dans [main.py#L157-L175](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/main.py#L157-L175).
2. **Recyclage préventif du WebSocket à l'approche de l'expiration du token :**
   - Vérifier périodiquement (ex. dans `_on_pong` toutes les 15s, plutôt que seulement sur `idle_for > 1800`) si `self.token` approche de l'expiration (ex. `_is_token_expired(self.token, leeway_seconds=300)` ou âge WS > seuil configurable) **et** s'il n'y a aucune session WebRTC active (ou dès la fermeture de la dernière session active), puis appeler `self.close()` pour forcer une reconnexion propre avec un token neuf.
   - *Point de vigilance / question ouverte pour revue :* Vérifier que `main.py` respecte bien le rate-limit SSO et ne crée pas d'interruption visible sur le serveur HLS si `go2rtc` consomme un flux au même moment (d'où le report tant qu'une session WebRTC est active, avec un max hard si vraiment bloquée).
3. **Durcir `send_websocket_message` & `stop_webrtc_stream` :**
   - Protéger `send_websocket_message` contre `sock is None` / `WebSocketException` avec log explicite en échec et retour booléen (sans crash silencieux de la coroutine d'offre).
   - Exécuter l'annulation/nettoyage d'état asyncio dans `stop_webrtc_stream` via `self.loop.call_soon_threadsafe(...)` et nettoyer aussi `_requested_webrtc_sessions`.
4. **Filet de sécurité ciblé (fallback `#305`) — conditionnel ou borné :**
   - Si le renouvellement préventif du token WS ci-dessus ne suffit pas à 100% (ex. état serveur Somfy corrompu même avant expiration du JWT), ajouter une détection bornée (ex. `N=2` échecs ICE consécutifs en `<120s` avec gathering OK + `0` paquets RTP/ICE entrants, cooldown + plafond) qui déclenche un recyclage contrôlé de `SomfyProtectWebsocket` + reprise du flux après `websocket.connection.ready`. **À garder désactivé/minimal tant que le fix token/reconnect P0 n'a pas été validé en durée réelle.**

### Phase P1 — Correction de la reconnexion WebRTC & `clientTimeout` (`#274` + `#302`)
1. **Débloquer le seuil `WEBRTC_STABLE_SECONDS` pour les sessions de ~59.5s :**
   - Avec l'exigence déjà ajoutée dans `08f5630` (`had_video` prouvant qu'au moins 1 segment vidéo / frame décodée a été produit), abaisser `WEBRTC_STABLE_SECONDS` de `60` à `30` (ou `45`) afin que les coupures saines à `59.3s–59.9s` (`clientTimeout`) réinitialisent systématiquement `_webrtc_reconnect_attempts` sans débloquer les sessions FHD défaillantes sans vidéo (`had_video=False`).
2. **Tester/implémenter le `video.webrtc.keep_alive` proactif :**
   - Lancer une tâche légère par session WebRTC active (suivie et annulée au hang-up/`close_session`) envoyant `video.webrtc.keep_alive` toutes les ~25–30s pour vérifier si cela supprime les `clientTimeout` à 60s sur Outdoor Camera 2.
3. **Corriger la propagation des timeouts et échecs de reconnexion :**
   - Dans `check_ice_connection_state` ([webrtc_handler.py#L626](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L626)) : remplacer `await pc.close()` par `await self.close_session(session_id)`.
   - Notifier `SomfyProtectWebsocket` (via callback `on_session_closed(session_id, reason)` ou similaire) quand `WebRTCHandler` ferme une session sur erreur/timeout (`ICE failed`, `ICE 20s timeout`, `HLS_TRACK_WAIT_SECONDS 30s`) afin d'envoyer `video.webrtc.hang_up`, libérer `_webrtc_current_sessions[device_id]` et déclencher le backoff borné de reconnexion si approprié.
   - Ajouter un watchdog (ex. `15s`) dans `_reconnect_webrtc_stream` après `start_webrtc_stream()` si aucune annonce `video.webrtc.session` n'arrive, et accepter `video.webrtc.hang_up` sur les sessions encore dans `_requested_webrtc_sessions`.
   - Élargir `_log_message_processing_error` pour journaliser toute `Exception` (hors `CancelledError`) et attacher un callback d'erreur aux tâches `_webrtc_reconnect_tasks`.

### Phase P2 — Fiabilité HLS, fraîcheur de playlist & MPEG-TS (`#274`)
1. **Expiration des playlists périmées & thread-safety HTTP :**
   - Horodater la dernière écriture réussie de segment vidéo par `device_id` et marquer l'état actif/reconnexion ; si le flux est arrêté (`stop_webrtc_stream`, épuisement des 3 retries) ou si aucun nouveau segment vidéo n'a été produit depuis un TTL (ex. `> 10–15s`), faire répondre `HLSHandler._do_get` par `503 Service Unavailable` (`Retry-After`) au lieu d'une playlist figée en `200 OK` (et purger `hls_segments[device_id]` sur `stop_webrtc_stream` / épuisement).
   - Utiliser `ThreadingHTTPServer` (ou `ReusableThreadingHTTPServer`) + un `threading.Lock` protégeant les lectures/écritures de `hls_segments[device_id]`.
2. **Propreté MPEG-TS & continuité HLS :**
   - **Ne jamais publier dans la playlist un segment avec `frame_count == 0`** ([webrtc_handler.py#L1450-L1461](file:///Users/alex/.minims/usr/src/github/SomfyProtect2MQTT/somfyProtect2Mqtt/somfy_protect/webrtc_handler.py#L1450-L1461)), ce qui élimine les segments audio-seul sans PCR vidéo sur PID 256.
   - Émettre `#EXT-X-DISCONTINUITY` dans `playlist.m3u8` lors d'un reset de muxer / reconnexion WebRTC (quand `video_pts`/`audio_pts` repartent à 0).
   - Étudier (P2b, optionnel selon tests VLC/go2rtc) le remplacement de l'ouverture/fermeture manuelle de `av.open(..., "mpegts")` par un flux continu ou le muxer `hls` natif de `libavformat` (`format="hls"`) pour conserver des Continuity Counters continus entre segments d'une même session, ainsi que l'alignement `audio_pts` / `video_pts` sur une base commune.

### Phase P3 — Diagnostics FHD & améliorations PLI (`#302`)
1. **Améliorer `_request_keyframe` :**
   - Fallback sur le `a=ssrc:` vidéo du SDP distant (`pc.remoteDescription`) si `getSynchronizationSources()` reste vide après un court délai ; relances PLI bornées (ex. toutes les 1.5s, max 3–4) tant qu'aucune frame vidéo décodée n'est reçue, puis arrêt immédiat dès réception vidéo.
   - Capturer le `session_id` explicitement dans le muxer pour `_notify_video_received`.
   - Supprimer le handler mort `@pc.on("icecandidate")`.
2. **Outillage diagnostique FHD (sans modifier la logique HD par défaut) :**
   - Ajouter en mode debug un log périodique des compteurs `pc.getStats()` (paquets RTP/octets/NACK/PLI sur pistes audio et vidéo) quand une session ne reçoit pas de vidéo dans les 10s, afin de confirmer définitivement sur `#302` ce qui vient de l'encodeur caméra vs transport.
3. **Hygiène dépôt / CI :**
   - Régénérer `somfyProtect2Mqtt/requirements/dev.txt` (sur `#306` ou une PR dédiée) pour débloquer l'update `black==26.12.0`.

---

## 4. Plan de vérification attendu (lors de l'implémentation)

- **Tests unitaires (`pytest`) :**
  - Sessions de `59.3s` avec `had_video=True` réinitialisant bien `_webrtc_reconnect_attempts`, tandis que `had_video=False` (même à `70s`) ne le réinitialise pas.
  - `reconnect=0` et sortie propre sur déconnexion WS + test de recyclage préventif quand le token est proche d'expiration et aucune session WebRTC n'est active (reporté si session active).
  - Propagation complète des fermetures sur ICE timeout `20s` et track timeout `30s` (nettoyage `hls_muxers`, `peer_connections`, `_webrtc_current_sessions`, envoi `hang_up`).
  - Watchdog `_reconnect_webrtc_stream` quand `video.webrtc.start` reste sans réponse.
  - `HLSHandler` renvoyant `503` après expiration/arrêt du flux ; exclusion des segments `frame_count == 0` ; présence d'`#EXT-X-DISCONTINUITY` après reset muxer.
  - Thread-safety de `stop_webrtc_stream` depuis un thread externe à `self.loop`.
- **Qualité :** `black --check`, `isort --check`, `pylint`, `python -m pytest -q`.
- **Validation terrain (`dev` / add-on `-dev`) :**
  - `momol001` (`#274`) : streaming continu > 15 min sans arrêt après 3 min ni playlist figée en `200 OK` en cas d'arrêt, vérification des logs VLC (disparition de `No PCR received` et réduction des discontinuités).
  - `Stylewarz3` (`#305` / `#302`) : tenue > 24h d'uptime sans perte des checks ICE entrants, validation des logs token/WS et capture stats FHD.
