# WebRTC / WebSocket / HLS — état des lieux et plan d’implémentation revu

> **Revue du 7 décembre 2026.** Les correctifs ont été préparés sur la base `08f5630` pour publication sur `dev` en version `2026.12.3a`. La section ci-dessous indique les résultats obtenus. Les sections 1 à 8 conservent les observations et les critères définis avant l’implémentation.

**Goal:** Corriger les défauts locaux de cycle de vie et de publication, rétablir les flux demandés après récupération WebSocket et valider séparément les problèmes terrain #274, #302 et #305.

**Architecture:** Conserver les threads et les couches existants. La boucle asyncio possède l’état des sessions ; les commandes MQTT y sont transférées. Un échec local doit libérer les deux couches, une offre périmée ne doit jamais remplacer le flux courant, et un STOP doit dominer une réponse tardive ou un redémarrage WebSocket.

**Tech Stack:** Python >=3.14 ; dépendances épinglées du projet, notamment aiortc 1.17.2, aioice 0.15.1, websocket-client 1.9.2 et PyAV installé. Aucune nouvelle dépendance prévue.

**Spec / sources:** Les retours GitHub liés dans la section 2, le code `08f5630` et les invariants de la section 5 constituent la spécification de cette révision. Le [premier état des lieux](2026-12-06-webrtc-websocket-state-and-plan.md) est conservé comme historique ; les décisions et conclusions du présent document le remplacent.

## État de l’implémentation locale au 7 décembre

| Ticket | Changements à examiner | Preuve locale | Validation restante |
|---|---|---|---|
| [#274](https://github.com/Minims/SomfyProtect2MQTT/issues/274#issuecomment-7424572953) | START et STOP par caméra, rejet des réponses périmées, temporisation des annonces et offres, trois reprises à 1, 2 et 5 secondes. Un flux ayant produit de la vidéo réarme le budget à partir de 45 secondes. Le cache HLS conserve les segments annoncés, retire le manifeste à l’arrêt et expire la vidéo figée à 15 secondes | Tests de commandes MQTT/REST, d’offres concurrentes et de reprise. HTTP réel et décodage de segments PyAV. Une pause audio de 1,75 seconde a reproduit la dérive des horodatages. Après correction, le test décode le TS suivant la reprise et mesure un écart audio/vidéo inférieur à 0,5 seconde | 30 minutes sur Outdoor Camera 2 avec VLC et go2rtc, renouvellements, coupure forcée et STOP |
| [#302](https://github.com/Minims/SomfyProtect2MQTT/issues/302#issuecomment-7420684663) | Négociation DTLS, association RTX au SSRC primaire pour les PLI, détection d’une réponse sans vidéo recevable, dimensions de la première image HLS avant réencodage. Une offre MQTT vidéo seule ne crée plus de piste audio sortante | Deux pairs aiortc réels sur la machine produisent une image sur le chemin MQTT et le pair émetteur reçoit un PLI. Une offre synthétique limitée au profil H264 Main est rejetée proprement. En debug les journaux indiquent les sections et formats vidéo, les compteurs RTP disponibles en fin de session et la présence éventuelle d’un rapport d’émission | Confirmer sur la caméra la réception de 1920 × 1080 avant réencodage, avec témoin HD, trois démarrages à froid et 30 minutes de lecture. Le mode HD reste le contournement. La réception du PLI par la caméra Somfy et les pertes éventuelles avant routage RTP restent à mesurer |
| [#305](https://github.com/Minims/SomfyProtect2MQTT/issues/305) | Le superviseur conserve intentions, budgets et cache HLS. Il remplace la connexion WebSocket et sa boucle après deux sessions de la même caméra présentant le motif ICE qualifié en 120 secondes. Il protège une autre caméra produisant de la vidéo fraîche, impose cinq minutes entre récupérations et deux par heure. Rejeu après READY avec le jeton courant. Le jeton rejeté ou proche de l’expiration est réévalué lors de la connexion | Rejet des doublons, absence de READY, changement de jeton concurrent, STOP entre deux connexions, report de récupération, plafond et réservation concurrente couverts. Le renouvellement périodique forcé d’une connexion saine à T−300 s ne fait pas partie de cette implémentation | 24 heures minimum sur deux caméras avec plusieurs renouvellements OAuth et mesure de la durée de reprise. La cause de l’incident chez Somfy reste inconnue |

**Contrôles du répertoire de travail.** `PYTHONASYNCIODEBUG=1 uv run --locked python -m pytest -q -W error` a passé 231 tests en 24,99 secondes. Black et isort ont validé les 14 fichiers Python modifiés ou créés. Les deux exports uv et `git diff --check` passent. Pylint ciblé sur les six modules de production donne 9,94/10 avec des observations de taille, de complexité, de gestion d’exception et d’accès à des méthodes privées.

**Ordre de revue.** Commencer par `business/mqtt.py`, `somfy_protect/websocket/state.py` et `somfy_protect/websocket/__init__.py` pour suivre un STOP pendant un redémarrage. Vérifier ensuite `somfy_protect/webrtc_handler.py` avec `tests/test_hls_http.py`, `tests/test_media_codecs.py` et `tests/test_webrtc_negotiation.py`. Les chemins sont relatifs à `somfyProtect2Mqtt/`. Les mesures en environnement Somfy figurent en section 7.

**PR.** La [#307](https://github.com/Minims/SomfyProtect2MQTT/pull/307), mise à jour de l’action Renovate vers 48.0.2, a été fusionnée sur `master` au commit `d84ab20` après ses deux contrôles verts. La [#306](https://github.com/Minims/SomfyProtect2MQTT/pull/306) présente deux échecs sur `01e7277`. L’export de ses dépendances a été régénéré dans un worktree local distinct et vérifié contre `uv.lock`. La #306 a ensuite été corrigée et fusionnée sur `master` au commit `9db1500` après ses deux contrôles verts. L’utilisateur a demandé la publication des correctifs WebRTC sur `dev` et de l’add-on dev en version `2026.12.3a`.

## Contraintes globales

- Analyse du 6 décembre 2026 ; code local `dev` à `08f5630`, un commit devant `origin/dev`. Aucun code de production modifié pendant cette revue, aucun commit local créé.
- Respecter `AGENTS.md` : petits changements, mêmes couches, clés de configuration et interfaces MQTT stables, Black/isort 120 colonnes, pytest, pylint ciblé.
- Ne pas promettre que des corrections locales suffisent à réparer le FHD propriétaire. Une issue terrain n’est résolue qu’après ses critères de validation, pas seulement après des tests verts.
- Ne pas réinitialiser sans borne le budget de récupération ; ne pas reconstruire toute la passerelle ni couper un autre flux sain pour traiter une caméra défaillante.
- Ne pas publier de jeton, credential TURN, ICE password, adresse privée ou SDP brut non expurgé dans les nouveaux diagnostics.
- Les changements ci-dessous sont des lots à reviewer séparément. Pas de refonte globale, nouveau framework, nouvelle option utilisateur ou migration du muxer sans preuve que cela est nécessaire.

## Review focus

1. START puis STOP puis réponse tardive, y compris annonce REST avec `request_session_id=null` : aucune reprise involontaire ; un nouveau START explicite reste possible (lot 1).
2. Ancienne offre, hang-up doublonné et timeout simultanés : préserver la session courante, fermer l’ancienne et ne consommer qu’une tentative (lots 1–2).
3. Token proche de l’expiration, authentification en échec et STOP pendant l’attente de READY : pas de boucle de reconstruction, fuite de threads ou reprise indésirable (lot 4).
4. Segment vide, audio seul et lecteur ayant déjà reçu l’ancienne playlist : aucune fausse séquence, aucun manifeste vide en 200, segments annoncés encore téléchargeables (lot 3).
5. Deux caméras dont une saine : échec ICE qualifié distinct d’une absence de vidéo FHD avec ICE établi ; récupération bornée qui respecte l’autre flux (lot 5).

## 1. État GitHub et dépôt vérifié

| Élément | État observé | Action de cette session |
|---|---|---|
| `dev` local | `08f5630`, devant `origin/dev` (`e2ed84c`) d’un commit ; documents locaux non suivis | Aucun push ni commit |
| `master` distant | `ef706110c4f487636014d92b5e81b567a972bdea`, vérifié par API GitHub ; les refs locales peuvent être anciennes | Aucun changement de branche |
| Dernière release | [2026.12.2](https://github.com/Minims/SomfyProtect2MQTT/releases/tag/2026.12.2), publiée le 4 décembre | Aucune publication |
| [PR #304](https://github.com/Minims/SomfyProtect2MQTT/pull/304) | Déjà fusionnée le 6 décembre à 16:39:41 UTC ; deux contrôles SUCCESS | Fusion antérieure à cette reprise, pas une action effectuée ici |
| [PR #306](https://github.com/Minims/SomfyProtect2MQTT/pull/306) | Seule PR ouverte lors du contrôle ; head `01e7277b183d4c5afce5da7d26bc37a08ddd54d2`, MERGEABLE mais UNSTABLE, deux contrôles FAILURE | Non fusionnée : condition utilisateur « tout au vert » non satisfaite |

La diff de #306 change Black de 26.10.1 à 26.12.0 dans `pyproject.toml` et `uv.lock`, pas dans `somfyProtect2Mqtt/requirements/dev.txt`. Le [journal CI](https://github.com/Minims/SomfyProtect2MQTT/actions/runs/47645709753/job/146070036308) confirme l’échec du contrôle d’export sur cette différence. Une correction de la branche Renovate puis une CI verte sont nécessaires ; ne pas forcer le merge ni prendre les contrôles de #304 comme preuve pour #306.

## 2. Ce que les retours terrain établissent

### #274 — sessions Outdoor Camera 2 et playlist figée

Le [commentaire demandé](https://github.com/Minims/SomfyProtect2MQTT/issues/274#issuecomment-7424572953) concerne **2026.12.0**. Il montre une vidéo fonctionnelle et des numéros de segments continus, puis un `clientTimeout`, aucun renouvellement visible dans les logs filtrés, et les mêmes huit URI encore servies près de dix minutes plus tard. Le WebSocket continue à recevoir événements et pongs. Les alertes TS/PCR peuvent être distinctes de l’arrêt du producteur.

Les mesures de sessions à 59,318–59,846 secondes proviennent d’un retour antérieur du même fil. Le seuil de stabilité de 60 secondes introduit ensuite est incompatible avec ce comportement, mais **ne prouve pas la cause du gel historique sur 2026.12.0**. Il faut garder cette distinction de versions.

Le commentaire demandé contient ses extraits directement et aucune pièce jointe. Un log anonymisé joint plus tôt dans le fil concerne un autre essai ; il ne remplace pas un log complet du gel final. L’absence d’offre dans un extrait filtré ne prouve pas à elle seule une absence d’envoi.

### #302 — corrections PLI/budget et FHD non résolu

Le [retour après 2026.12.2](https://github.com/Minims/SomfyProtect2MQTT/issues/302#issuecomment-7420684663) confirme la compatibilité HD et le nettoyage du timeout HLS, et demande d’attendre un SSRC et de lier le budget à une preuve vidéo. `08f5630` contient ces deux ajustements : attente jusqu’à cinq secondes et condition `had_video` en plus de la durée.

Le [retour suivant](https://github.com/Minims/SomfyProtect2MQTT/issues/302#issuecomment-7434447026) observe beaucoup d’audio et presque aucune vidéo FHD ; le témoin TURN-only HD fonctionne alors que l’essai FHD reçoit zéro paquet vidéo. Le [corps de l’issue](https://github.com/Minims/SomfyProtect2MQTT/issues/302) décrit déjà les essais infructueux de PLI sur le SSRC SDP, de PLI répétés et de changements H264. **Ne pas présenter ces mêmes essais comme un remède FHD inédit.** La résolution réellement diffusée à l’application officielle reste à vérifier.

Ces observations situent la panne avant le décodage vidéo réussi et le muxage HLS. Elles favorisent une piste d’initialisation caméra ou de signalisation, sans exclure une section vidéo refusée ou des paquets perdus avant les compteurs RTP. Aucun SDP brut des essais FHD n’est fourni dans ces commentaires. Le réglage HD est le contournement terrain établi.

### #305 — récupération WebSocket validée, cause inconnue

Lire le [corps de l’issue](https://github.com/Minims/SomfyProtect2MQTT/issues/305), les [expériences manuelles](https://github.com/Minims/SomfyProtect2MQTT/issues/305#issuecomment-7457192860) et la [récupération automatique](https://github.com/Minims/SomfyProtect2MQTT/issues/305#issuecomment-7459153086).

La panne HD touche plusieurs caméras après plusieurs heures : gathering et STUN fonctionnent, les checks ICE sortent, aucun check/réponse entrant n’est observé. Nettoyer les contextes puis recréer le handler ne suffit pas ; recréer ensemble WebSocket et boucle asyncio rétablit le flux. Le dernier essai automatique qualifie deux échecs en 120 secondes, attend READY et borne les récupérations ; l’auteur annonce une reprise en environ 3,4 secondes dans ce scénario. La tenue longue durée reste en cours de validation.

**Conclusion permise :** la reconstruction complète est un contournement validé par le rapporteur. **Conclusion non permise :** le token OAuth expiré est la cause démontrée, ou la pile locale est entièrement innocentée. Plusieurs variables sont remplacées ensemble et la panne survient aussi sans erreur token/déconnexion préalable. Les pongs ne prouvent pas que la signalisation média atteint la caméra.

## 3. Bugs locaux et preuves

Chemins relatifs au dépôt ; lignes relevées sur `08f5630`. « Reproduit » désigne une sonde hors ligne utilisant les méthodes du projet, avec vrais peers/PyAV/HTTP lorsque précisé ; ce n’est pas une reproduction de la panne caméra après plusieurs heures.

| ID / priorité | Défaut, scénario et conséquence | Preuve code / état de vérification |
|---|---|---|
| B1 / P1 | Une session de 59,3 s avec vidéo ne réarme pas le budget ; une série de sessions pourtant lisibles épuise les trois **reprises** autorisées | `websocket/__init__.py:47,446–448,462–472` sous `somfyProtect2Mqtt/somfy_protect/`. Reproduit : compteur 2 → 3 avec `had_video=True`. Le premier démarrage est distinct des trois reprises |
| B2 / P1 | Le timeout ICE ferme seulement le peer ; les fermetures locales ICE/DTLS/HLS ne terminent pas la propriété de session côté WS et ne programment pas de reprise | `webrtc_handler.py:467,485,622–626,797–818,1133–1141` ; `websocket/__init__.py:426–449`. Reproduit avec vrai peer : `closed` encore enregistré dans les deux maps média. Un muxer go2rtc démarré peut nettoyer plus tard à 30 s ; l’état WS reste dépendant d’un hang-up extérieur |
| B3 / P1 | START → STOP avant annonce → annonce tardive : la caméra redevient courante. STOP ne retire pas les requêtes pendantes ; mutations et `task.cancel()` depuis Paho | `business/mqtt.py:243–249` ; `websocket/__init__.py:270–301,497–520`. Reproduit. Ne pas casser les annonces `request_session_id=null` admises pour le démarrage via REST |
| B4 / P1 | Annonces A puis B, offre B, hang-up A, offre A tardive : A reste autorisée, son offre ferme B | `websocket/__init__.py:430–441,507–527` ; `webrtc_handler.py:382–385,425–426`. Reproduit avec vrais peers : WS désigne B, média désigne A, peer B fermé. Le test actuel du hang-up seul ne couvre pas l’offre suivante |
| B5 / P1 | Envoi perdu ou absence d’annonce : la tâche de reprise s’achève sans surveillance. La demande reste pendante ; les IDs requête/session différents peuvent laisser un contexte orphelin | `websocket/__init__.py:282–285,460–475,514–520,1011–1017` ; `webrtc_handler.py:666–667,694`. Reproduit socket déconnecté : un essai consommé, une demande pendante, aucune tâche restante. « Answer sent » peut aussi être journalisé alors que le callback n’a rien envoyé |
| B6 / P1 | L’URL du WebSocket garde le token de construction lors des reconnexions internes ; le refresh REST met à jour une autre copie | `websocket/__init__.py:106–109,208–217` ; `sso/__init__.py:238–242` ; `.venv/.../websocket/_app.py:423,603–607`. Réutilisation de `self.url` vérifiée dans websocket-client 1.9.2. L’erreur explicite `websocket.error.token` ferme en revanche le WebSocketApp et permet sa reconstruction |
| B7 / P1 | Si `_load_token()` lève dans le constructeur, les threads déjà démarrés ne sont jamais récupérés par le `finally` de main | `websocket/__init__.py:83,101,106` ; `main.py:68–78`. Reproduit avec exception injectée : deux threads daemon encore vivants. Des échecs successifs les accumulent |
| B8 / P1 | Playlist figée en 200 sans limite de fraîcheur après arrêt ; au nouvel init les anciens TS deviennent immédiatement 404, même s’ils ont déjà été annoncés | `webrtc_handler.py:135–155,935–967,1482–1494`. Reproduit avec HTTP réel. Fraîcheur du manifeste et rétention des anciens segments sont deux contrats distincts |
| B9 / P1 | Premier segment sans données : manifeste sans URI en 200. Un segment vide ultérieur peut avancer MEDIA-SEQUENCE sans changer les URI ; les TS audio seuls sont publiés | `webrtc_handler.py:1213–1215,1406–1411,1450–1461,1496–1497,1521`. Reproduit avec PyAV/HTTP. `frame_count` compte des appels encode réussis, pas nécessairement des paquets vidéo muxés ; le filtre `frame_count > 0` seul est insuffisant |
| B10 / P2 | Un GET segment lent bloque les GET playlist de toutes les caméras ; lecture test-d’existence/indexation exposée au nettoyage concurrent | `webrtc_handler.py:135–138,164,171,880,915–921`. Blocage reproduit avec serveur HTTP réel et deux requêtes synchronisées par Event |
| B11 / P2 | Reset PTS non marqué à la reprise ; cible HLS recalculée selon la fenêtre, donc variable | `webrtc_handler.py:969–987,1200–1209,1499–1511`. TARGETDURATION 2 → 3 → 2 reproduit avec des durées 1,01 s, 2,1 s puis huit fois 1,01 s. Marqueur de discontinuité absent dans le générateur |
| B12 / P2 | Réécriture DTLS globale : une offre imposant `setup:passive` reçoit elle aussi une réponse passive, qui devrait être active | `webrtc_handler.py:447–451`. Reproduit avec négociation synthétique aiortc. Défaut d’interopérabilité réel, **pas** une explication d’un essai où le transport DTLS audio/vidéo commun est déjà établi |
| B13 / P2 | Un premier paquet RTX peut faire envoyer l’unique PLI applicatif au SSRC de retransmission plutôt qu’au SSRC vidéo primaire | `webrtc_handler.py:767–795` ; `.venv/.../aiortc/rtcrtpreceiver.py:542–558`. Reproduit avec vrai receiver : primaire 111, RTX 222, cible PLI 222. Aucun élément ne prouve l’usage de RTX dans les essais FHD concernés |
| B14 / P1 | Une erreur répétée de flush laisse le conteneur actif ; la boucle réessaie sa clôture sans suspension et affame la boucle asyncio | `webrtc_handler.py:1170–1176,1413–1470`. Reproduit par le coordinateur : encodeur levant ValueError, trois clôtures consécutives avant un seul callback `call_soon` ; conteneur toujours actif. Une sonde bornée interrompt la troisième tentative pour éviter de bloquer le processus |
| B15 / P1 | Après une première frame, une piste qui ne livre plus rien mais reste ouverte n’est plus surveillée par le timeout de démarrage ; ICE peut rester connecté et la session WS courante sans reprise | `webrtc_handler.py:1014–1033,1133–1141,1158–1191`. Analyse statique : `video_ready` reste vrai, `track.recv()` n’a pas d’échéance après la première frame. Scénario conditionnel à une session maintenue ouverte ; non reproduit sur caméra. Le TTL HTTP seul rend le gel visible mais ne rétablit pas la production |

Compléments vérifiés : `_log_message_processing_error` ne récupère que RuntimeError/ValueError (`websocket/__init__.py:200–206`), et les tâches de reprise n’ont pas de callback d’erreur. Une reconstruction perd les intentions et les index HLS en mémoire, ferme le serveur et laisse temporairement `mqtt_client.websocket_client` sur l’ancienne instance (`main.py:69–78`, `webrtc_handler.py:879–887`). Ce sont des points obligatoires du lot 4.

Les nouveaux `av.open(..., format="mpegts")` redémarrent les continuity counters. Une sonde PyAV reproduit aussi un TS audio seul sans PCR. Ces observations sont cohérentes avec VLC, sans prouver qu’elles causent l’arrêt des nouveaux segments. Les horloges audio/vidéo différentes peuvent dériver après une pause ; mesurer cette dérive avant de modifier les PTS.

## 4. Corrections apportées au raisonnement du premier plan

- Ne plus qualifier l’expiration OAuth de cause prouvée de #305. La reconnexion avec URL ancienne est un défaut distinct et vérifiable.
- Ne pas confondre « vidéo observée une fois » avec « réception stable pendant toute la session ». Le correctif B1 garde une preuve vidéo et un seuil plus court ; il ne garantit pas une vidéo sans pause.
- Le hang-up d’une demande inconnue retire son contexte **avant** de vérifier l’ownership. Le premier plan affirmait à tort que ce contexte fuit systématiquement ; les problèmes réels concernent les demandes pendantes et les IDs distincts.
- Ne pas recycler à T−300 s tout en ne rafraîchissant qu’à T−60 s. Une sonde confirme qu’à T−180 s `_load_token()` rend encore le même token : ce plan provoquerait des reconstructions répétées.
- Ne pas simplement purger `hls_segments[device_id]` pour obtenir un 503 : l’absence du device donne actuellement 404 et supprime aussi les TS déjà promis aux lecteurs.
- Exclure les segments invalides **et** corriger leur numérotation dans le même lot ; le défaut B9 existe déjà pour des conteneurs vides.
- Le handler aiortc `icecandidate` est sans émission correspondante dans cette version ; sa suppression est un nettoyage secondaire. Les candidats sont envoyés par `_send_answer_and_candidates`.
- Ne pas attendre indéfiniment une fenêtre sans session pour recycler un flux qui se renouvelle continuellement. Prévoir un report borné, avec état de lecture conservé et sans couper un autre flux sain.

## 5. Contrats que l’implémentation doit préserver

| Entrée / événement | État et effet attendus |
|---|---|
| START utilisateur par MQTT/REST | Intention enregistrée avant la demande ; compatible avec `request_session_id=null` ; pas de doublon par caméra |
| STOP | Retrait de l’intention, demandes/temporisateurs invalidés, fermeture locale et hang-up si session connue/socket disponible ; aucun futur événement ancien ne relance le flux |
| Nouvelle annonce B pour une caméra | B devient seule session courante admissible ; retrait de l’ownership de A et fermeture sûre de ses ressources |
| Offre A périmée | Ignorée avant toute fermeture du peer courant ; revalidation après attente du verrou de négociation si nécessaire |
| Timeout local / ICE failed / remote hang-up | Transition idempotente par session ; nettoyage média + WS ; au plus une reprise si le flux reste demandé |
| Envoi start/answer/candidate échoué | Échec observable par l’appelant et récupération bornée ; jamais un faux succès logué |
| Reconstruction WS | Intention et séquence de publication survivent ; aucun rejeu avant READY ; STOP pendant la transition prioritaire ; ancien pointeur MQTT retiré sans effacer une nouvelle instance |
| Publication HLS | TS avec vidéo réellement muxée, manifeste complet et snapshot cohérent ; un segment non publié ne change pas la séquence des segments conservés |
| Arrêt / reprise / vieux GET TS | Manifestes périmés en 503 selon délai borné ; TS déjà annoncés conservés pendant une rétention bornée ; mémoire et disque bornés |

Le contrat HLS suit les règles de [séquence/rétention](https://www.rfc-editor.org/rfc/rfc8216.html#section-6.2.2), de [discontinuité](https://www.rfc-editor.org/rfc/rfc8216.html#section-4.3.2.3) et de [cible fixe](https://www.rfc-editor.org/rfc/rfc8216.html#section-6.2.1). Une discontinuity sequence doit rester cohérente quand le marqueur sort de la fenêtre. Un changement du nombre de pistes compte aussi comme discontinuité. La cible fixe doit couvrir les durées réelles ; la fixer à une valeur arbitraire sans traiter les dépassements ne suffit pas.

## 6. Lots d’implémentation proposés

Les interfaces nouvelles ci-dessous sont **proposées**, pas présentes dans `08f5630`. Les noms privés peuvent être adaptés en revue, mais les contrats et scénarios ne doivent pas disparaître. Chaque lot commence par les tests rouges ciblés, se termine par tests verts et revue du diff. Aucun commit n’est demandé dans cette session.

### Lot 1 — Propriété des sessions et commandes utilisateur (B3, B4, B5)

**Fichiers :** `somfyProtect2Mqtt/somfy_protect/websocket/__init__.py`, `somfyProtect2Mqtt/business/mqtt.py`, `somfyProtect2Mqtt/tests/test_webrtc_sessions.py`, `somfyProtect2Mqtt/tests/test_issue_274_webrtc.py`.

**Interface :** conserver les signatures publiques `start_webrtc_stream` et `stop_webrtc_stream` ; transférer les mutations à la boucle propriétaire. `send_websocket_message(self, message: dict) -> bool` doit signaler succès/échec ; adapter tous ses appelants dont `WebRTCHandler.send_websocket`. Associer chaque demande à `(site_id, device_id)` et distinguer request ID / session ID. Garder la compatibilité REST et des autres clients.

- [ ] Ajouter les tests START → STOP → annonce tardive, puis nouveau START ; variantes identifiant explicite et null ; aucun ancien offer/candidate accepté après STOP.
- [ ] Couvrir START A → STOP → START B → annonce tardive A avec request ID null, via le vrai chemin de commande MQTT/REST, ainsi que l’échec REST. Une génération locale ne corrèle pas une réponse anonyme : conserver le null REST non ambigu, mais refuser d’adopter un null ambigu ; récupérer B par une demande WebSocket explicitement corrélée et bornée. Si le protocole de la caméra ne permet pas cette récupération, exposer cet échec sans adopter A ni relancer à l’infini.
- [ ] Ajouter A → B → offre B → hang-up A → offre A ; vérifier B vivant, A retirée des sets/maps, aucune reprise de B. Tester aussi A déjà en attente du verrou quand B devient courant.
- [ ] Faire échouer ces tests sur la base ; sérialiser start/stop, invalider les demandes et vérifier la session courante avant négociation. Tester l’appel réel depuis un thread externe, en mode asyncio debug.
- [ ] Faire remonter les envois échoués (socket absent, fermé pendant send, exception WebSocket), sans log de succès ni exception perdue ; récupérer les erreurs de tâches hors annulation.
- [ ] Vérifier avec `python -m pytest -q somfyProtect2Mqtt/tests/test_webrtc_sessions.py somfyProtect2Mqtt/tests/test_issue_274_webrtc.py` : tous verts, pas de coroutine non attendue créée par les nouveaux tests.

### Lot 2 — Terminaison locale et reprise bornée (B1, B2, B5)

**Fichiers :** les deux modules WebSocket/WebRTC, `test_webrtc_sessions.py`, `test_websocket_shutdown.py` sous les répertoires existants.

**Interface :** ajouter à `WebRTCHandler` un callback facultatif `on_session_failed(session_id: str, reason: str) -> None`, appelé sur sa boucle pour les échecs locaux, après capture des diagnostics et nettoyage. La couche WS termine idempotemment la session ; une fermeture intentionnelle/remplacement ne doit pas reboucler dans le callback d’échec. Exclure la tâche courante des annulations/awaits de ses propres ressources.

- [ ] Tester ICE checking 20 s sans hang-up serveur, échec ICE/DTLS, première vidéo absente à 30 s, puis hang-up retardé : maps des deux couches libérées, une seule reprise, aucun dossier/tâche abandonné.
- [ ] Tester 59,3 s + vidéo : budget réarmé ; 70 s sans vidéo : budget non réarmé. Choisir `WEBRTC_STABLE_SECONDS = 45` avec seuil testé à 44,9/45 s et garder `had_video` ; documenter qu’il s’agit d’une session ayant produit de la vidéo, pas d’une mesure de réception continue.
- [ ] Tester demande sans annonce : watchdog de **15 s**, fermeture de la demande, reprises `[1, 2, 5]`, maximum trois reprises et arrêt. Une annonce valide annule le watchdog ; STOP et fermeture empêchent toute suite. Distinguer annonce absente d’offre absente après annonce, également bornée.
- [ ] Après épuisement, conserver un état suspendu par génération de demande dans le superviseur : une reconnexion ordinaire ne recrée pas trois essais. Réarmer seulement sur nouveau START explicite ou succès établi selon B1. Tester échec pendant que la tâche de reprise est encore active, sans auto-await/auto-annulation ni tentative suivante perdue.
- [ ] Implémenter ces transitions avec les structures existantes. Ne pas dépendre d’un hang-up extérieur pour sortir d’un échec local ; ne pas réinitialiser le budget sur la seule annonce.
- [ ] Exécuter `python -m pytest -q somfyProtect2Mqtt/tests/test_webrtc_sessions.py somfyProtect2Mqtt/tests/test_websocket_shutdown.py` : vert, doublons et tâches finalisées vérifiés.

### Lot 3 — Publication HLS et continuité (B8–B11, B14, B15)

**Fichiers :** `somfyProtect2Mqtt/somfy_protect/webrtc_handler.py`, `somfyProtect2Mqtt/tests/test_hls_http.py`, `somfyProtect2Mqtt/tests/test_media_codecs.py`, les tests HLS existants dans `test_webrtc_sessions.py` et `test_issue_274_webrtc.py`.

**Interface :** `_close_hls_segment` ne publie qu’après fermeture réussie, TS non vide et paquet vidéo effectivement muxé, y compris au flush. La séquence des médias publiés est indépendante des tentatives de fichiers. Le cache publié survit à la reconstruction nécessaire du handler ; manifeste et TS retirés ont des expirations distinctes.

- [ ] Tester vide → valide → vide → valide et audio seul avec vrai PyAV : avant première publication 503, ensuite anciennes URI inchangées si rejet, aucun changement de séquence pour les médias conservés ; fichiers rejetés supprimés.
- [ ] Tester transfert du cache publié au reset/init, puis reconstruction réelle au lot 4 : les TS annoncés restent accessibles pendant rétention. Garder si possible le listener HTTP vivant au remplacement ; s’il doit être fermé/rebindé, le contrat est un 200 dès la prochaine requête après son rétablissement dans la fenêtre de rétention, pas une disponibilité TCP continue imaginaire. Manifeste stoppé/périmé : 503 avec Retry-After, pas 404 par purge. Fraîcheur : **15 s** depuis la dernière publication vidéo, horloge monotone ; STOP rend immédiatement le manifeste indisponible. Réévaluer 15 s uniquement sur mesure du temps réel de reprise, sans servir indéfiniment du périmé.
- [ ] Conserver les TS retirés au minimum pendant durée du segment + durée de la plus longue playlist qui le référençait, avec nettoyage borné. Ne jamais garder un verrou pendant réseau, FFmpeg ou suppression lente.
- [ ] Tester un GET segment suspendu et un GET playlist en parallèle par Event ; utiliser `ThreadingHTTPServer`, un délai de socket et un snapshot protégé par verrou court. Éviter qu’un ancien serveur pointe vers un nouveau handler via la variable de classe globale.
- [ ] Ajouter marqueur de discontinuité sur reset de timeline ou changement de pistes et compteur persistant à l’éviction du marqueur. Tester les playlists successives et le numéro des segments encore présents.
- [ ] Conserver la cadence de coupe à **1 s**, fixer **TARGETDURATION=2** et mesurer EXTINF sur les bornes PTS/durée des paquets muxés, non sur le temps CPU/mural. Valider la valeur sérialisée à trois décimales : **2,499 s accepté ; 2,500 s ou plus rejeté**. Un rejet ne change ni manifeste, ni séquence, ni fraîcheur ; supprimer le fichier et marquer une discontinuité au prochain segment admis si un trou média existe. Tester les bornes et leur éviction de fenêtre. Mesurer la dérive lors d’une pause audio avant de changer les bases temporelles.
- [ ] Injecter erreurs de flush, fermeture et lecture du TS : libérer container/streams/start dans une finalisation sûre et terminer le muxer via la transition d’échec locale si sa continuation n’est plus sûre. Pas de re-clôture active sans suspension. Vérifier un heartbeat asyncio exécuté, manifeste/séquence publiés préservés, aucune ressource abandonnée ; erreurs répétées consomment le budget borné et rendent ensuite le manifeste indisponible.
- [ ] Surveiller aussi la vidéo **après** le démarrage, indépendamment des GET HTTP : si aucune frame décodée/aucune publication vidéo valide ne progresse pendant 15 s, déclencher une seule transition locale d’échec du lot 2, sous budget. Tester une frame puis `recv()` bloqué avec audio/ICE toujours vivants, ainsi que des segments trop longs rejetés de manière répétée ; une première preuve vidéo ancienne ne protège pas ce flux. En mode MQTT, appliquer cette surveillance à la réception des frames sans dépendre d’un muxer HLS.
- [ ] Exécuter `python -m pytest -q somfyProtect2Mqtt/tests/test_hls_http.py somfyProtect2Mqtt/tests/test_media_codecs.py somfyProtect2Mqtt/tests/test_webrtc_sessions.py somfyProtect2Mqtt/tests/test_issue_274_webrtc.py` : vert. Réserver migration muxer HLS natif à un lot séparé si les essais lecteurs démontrent sa nécessité.

### Lot 4 — Authentification et reconstruction WS avec reprise (B6, B7)

**Dépendances :** contrats de sessions des lots 1–2 et état publié HLS du lot 3.

**Fichiers :** `somfyProtect2Mqtt/main.py`, `somfyProtect2Mqtt/somfy_protect/websocket/__init__.py`, tests shutdown/SSO existants, nouveau `somfyProtect2Mqtt/tests/test_websocket_recovery.py`, README.

**Interface :** le superviseur existant possède l’intention de lecture et les compteurs de récupération qui doivent survivre à la reconstruction ; la nouvelle instance doit réutiliser cet état sans partager les peers/tâches de l’ancienne. Étendre l’état `ws_state` existant plutôt que créer un nouveau gestionnaire global. Les commandes reçues pendant l’absence de WS doivent garder START/STOP dans l’ordre ; aucune commande ne doit viser une boucle déjà fermée.

- [ ] Tester token load qui échoue plusieurs fois : aucun thread/serveur abandonné. Charger le token avant démarrage des workers ou garantir le rollback intégral du constructeur.
- [ ] Tester perte de connexion après renouvellement REST : prochain handshake avec token courant et sortie de `run_forever` vers le superviseur. Passer `reconnect=0` seulement avec la reprise READY et les intentions persistantes couvertes dans le même lot.
- [ ] Tester `websocket.error.token` ; prendre un token courant sous le verrou SSO existant. Si la politique préventive choisit T−300 s, utiliser la même marge pour charger/rafraîchir et ne recycler qu’une fois pour un token donné. Token sans échéance : pas de reconstruction en boucle.
- [ ] Tester deux flux demandés → close/reconstruction → READY : une seule reprise par caméra ; STOP reçu avant READY supprime la reprise concernée. Index HLS uniques et cache des anciennes URI préservés.
- [ ] Identifier la génération de connexion et rejouer uniquement les intentions éligibles, une seule fois après READY. Imposer **15 s entre ouverture WS et READY**, même si les pongs arrivent. Tester READY absent, doublonné et provenant de l’ancienne génération ; une caméra suspendue après épuisement ne repart pas sur le nouveau READY. Fermer puis appliquer le backoff existant si READY n’arrive pas.
- [ ] Tester l’ancien pointeur MQTT retiré au close, sans retirer le pointeur d’une instance plus récente, puis appels START/STOP durant l’intervalle. Préserver les budgets/cooldowns au niveau du superviseur.
- [ ] Vérifier le rythme réel du superviseur : son délai de cinq secondes est calculé depuis le dernier redémarrage, pas systématiquement après toute coupure. Éviter le churn sur authentification refusée et respecter le rate-limit SSO existant.
- [ ] Exécuter `python -m pytest -q somfyProtect2Mqtt/tests/test_websocket_recovery.py somfyProtect2Mqtt/tests/test_websocket_shutdown.py somfyProtect2Mqtt/tests/test_sso_rate_limit.py` : vert ; documenter dans README la reprise et ses limites.

### Lot 5 — Récupération qualifiée de #305, pas de confusion avec #302

**Dépendances :** lots 1–4. **Fichiers :** WebRTC/WebSocket, main, `test_websocket_recovery.py`, README.

**Interface :** relever les stats **avant** de fermer le peer ; remonter l’échec et son motif au superviseur. Dans aiortc installé, `candidate-pair.requestsSent`, `requestsReceived` et `responsesReceived` sont disponibles (`rtcicetransport.py:406–408`, `stats.py:139–143`). Agréger toutes les paires et distinguer « absent » de zéro. Ne pas utiliser l’absence de RTP vidéo comme critère ICE.

- [ ] Tester deux échecs en **120 s** : gathering terminé, preuve positive de découverte STUN réussie (srflx local ou transaction de découverte réussie), checks envoyés >0, requêtes/réponses reçues =0, ICE non établi. Gathering host-only avec STUN indisponible : non qualifié. Une défaillance FHD avec ICE connecté ne qualifie jamais ce déclencheur.
- [ ] Tester compteur de tentative/cooldown survivant à la reconstruction : **cooldown 300 s, maximum deux reconstructions automatiques par heure**. Stats absentes : diagnostic insuffisant, pas de déclenchement hasardeux. Dédupliquer les notifications d’une même session.
- [ ] Si une autre caméra produit réellement de la vidéo fraîche, différer au maximum **120 s** la décision de reconstruction globale ; une intention ou un vieux drapeau `had_video` n’est pas une preuve de flux sain. Si la caméra est encore saine à l’échéance, abandonner cette récupération globale et exposer la suspension de la caméra en échec, sans couper le flux sain. Si toutes sont bloquées, la reconstruction est permise. Réserver atomiquement un seul slot/quota/cooldown global avant le remplacement ; tester deux déclenchements simultanés et les deux scénarios de report.
- [ ] Réutiliser la reconstruction et le rejeu après READY du lot 4, sans nouveau redémarrage Python/MQTT. Tester STOP pendant récupération et plafond atteint : arrêt explicite et manifeste indisponible, pas de boucle silencieuse.
- [ ] Exécuter `python -m pytest -q somfyProtect2Mqtt/tests/test_websocket_recovery.py` ; valider ensuite le scénario matériel de #305. Ce lot est un contournement de disponibilité, pas une démonstration de la cause OAuth.

### Lot 6 — Interopérabilité vérifiable et diagnostic FHD (B12, B13)

**Fichiers :** WebRTCHandler, `test_webrtc_sessions.py`, nouveau `somfyProtect2Mqtt/tests/test_webrtc_negotiation.py`, README pour l’état HD/FHD.

- [ ] Tester offres DTLS active/passive/actpass et garder des rôles complémentaires ; préserver la compatibilité des offres Somfy actpass connues. Limiter la préférence passive à un cas où elle est valide, au lieu du remplacement global.
- [ ] Tester SSRC primaire/RTX : PLI sur le primaire ; pas de polling infini si aucun SSRC exploitable. Les relances PLI restent bornées et distinctes du diagnostic FHD ; ne pas les présenter comme solution déjà validée.
- [ ] Diagnostiquer par MID les sections m=video, directions, PT/apt, profil H264, BUNDLE et setup DTLS. Distinguer rejet dans la réponse **locale** (port 0), direction sans réception et vidéo acceptée mais absente ; un port 0 dans une offre `a=bundle-only` ne suffit pas à conclure au rejet. Sonde aiortc existante : une offre avec seul H264 Main `4d0028` peut garder l’audio et refuser la vidéo sans exception ; **ce n’est pas une preuve de la même offre chez Somfy**.
- [ ] Relever les deltas `inbound-rtp` paquets/octets/pertes/NACK, le jitter comme jauge instantanée, et `remote-outbound-rtp` émission caméra si un Sender Report existe. Son absence signifie inconnu. Mesurer séparément PLI demandé et effectivement transmis (l’envoi peut absorber une ConnectionError), première frame décodée, premier segment et dimensions ; `getStats()` ne fournit pas un `pliCount` ou `framesDecoded` à supposer existant.
- [ ] Comparer HD/FHD et, si accessible, l’application officielle de façon autorisée et anonymisée. Si nécessaire, sonde ponctuelle locale après SRTP/parsing avant `route_rtp`, puis résultat destinataire/aucun par PT et SSRC pseudonyme stable pour la session, sur une même fenêtre ; échecs SRTP/parsing comptés séparément. N’émettre ni payload, ni SDP brut, IP/candidats ou credentials. Un paquet non routé peut être ignoré silencieusement. Ajouter cette instrumentation ciblée seulement si les métriques publiques ne localisent pas la perte.
- [ ] Exécuter `python -m pytest -q somfyProtect2Mqtt/tests/test_webrtc_negotiation.py somfyProtect2Mqtt/tests/test_webrtc_sessions.py`. Laisser explicitement #302 ouverte tant que la vidéo FHD réelle n’est pas démontrée ; HD documenté comme contournement.

### Lot 7 — PR de dépendances, indépendant

- [ ] Sur la branche de #306 uniquement, régénérer l’export avec `uv export --locked --no-hashes --only-group dev --output-file somfyProtect2Mqtt/requirements/dev.txt` ; vérifier que la diff correspond au lockfile, sans mélanger les corrections vidéo.
- [ ] Attendre les contrôles de la nouvelle tête, revoir diff et mergeability, puis fusionner seulement si tout est vert et aucune revue bloquante. Ne pas utiliser l’autorisation conditionnelle de merge pour forcer une CI rouge.

## 7. Preuves de validation et critères de clôture

### Exécuté pendant l’analyse

- `.venv/bin/python -m pytest -q` : **190 passed, 1 warning, 18,73 s**. Avertissement de coroutine `WebRTCHandler.close_session` jamais attendue dans un test mocké de stream_stop. Il reste à corriger le test/diagnostiquer son teardown lors de l’implémentation ; les tests verts ne prouvent pas l’absence des défauts listés.
- Le coordinateur a reproduit la consommation de budget à 59,3 s avec vidéo, la réutilisation d’un token à T−180 s malgré une politique T−300 s et le défaut de séquence lors d’un segment sauté.
- Une sonde supplémentaire du coordinateur a confirmé B14 : plusieurs clôtures sur erreur de flush sans exécution du heartbeat asyncio ; arrêt explicite de la sonde avant toute boucle infinie.
- Deux revues `gpt-6.2-astra` (WebSocket, négociation) et une revue `gpt-6.2-sol` (HLS) ont fourni des avis indépendants. Reproductions croisées : START/STOP tardif, ancienne offre fermant le nouveau peer, demande perdue, timeout ICE, fuite de constructeur ; sondes PyAV/HTTP, DTLS et RTX. Le coordinateur a recoupé les chemins et les lignes avant synthèse.
- Ces trois agents ont ensuite relu le plan : les cas REST null ambigus, READY absent/doublonné, budgets persistants, découverte STUN réellement prouvée, arbitrage global, dépassements/échecs HLS et mesure FHD avant réencodage ont été intégrés à la seconde passe. B15 est un complément statique du coordinateur, explicitement à tester.
- Ce document n’affirme pas que Black/isort/pylint ont été relancés pendant cette nouvelle analyse. Pas de code modifié nécessitant un nouveau passage des formatters. Aucun test de caméra ni capture de l’application officielle exécuté ici.

### À exécuter sur l’implémentation, avant publication

`python -m black --check` et `python -m isort --check-only` sur les fichiers Python touchés, pylint ciblé, puis `python -m pytest -q` complet. Exécuter les tests thread/teardown avec debug asyncio ; aucune tâche, coroutine ou ressource abandonnée acceptable. Vérifier la parité des requirements exportés comme en CI.

| Issue | Critère terrain obligatoire | Ce qui ne suffit pas |
|---|---|---|
| #274 | Outdoor Camera 2, HD, VLC et go2rtc : **au moins 30 min** incluant de nombreux renouvellements ; journal monotone des GET et progression des frames décodées par les lecteurs ; reprise mesurée séparément sur renouvellement nominal et coupure forcée ; séquence cohérente ; arrêt/épuisement visible en 503 ; STOP sans retour spontané ; téléchargement d’un ancien TS après rétablissement du listener | Un segment lisible ou quelques minutes avant épuisement ; disparition isolée d’un warning VLC ; HTTP 503 sans preuve de reprise du lecteur |
| #302 | Sur la caméra concernée : vidéo **1920×1080 décodée à l’entrée `track.recv()` avant overlay/réencodage**, puis lecture HLS vérifiée ; au moins 30 min et trois démarrages à froid, témoin HD préservé. Si NAL vérifiées, SPS/PPS identifiées dans SDP/RTP source et IDR dans RTP source. Résolution appli officielle utile si accessible, sans bloquer une preuve FHD indépendante | ICE/DTLS/audio seuls ; SDP annonçant FHD ; PLI demandé ; NAL/dimensions du TS généré localement seules ; arrêt propre après timeout. Sans preuve FHD, le volet FHD reste ouvert |
| #305 | Essai **au moins 24 h**, traversant plusieurs renouvellements OAuth et demandes HD ; injection du motif ICE sans entrants, récupération/rejeu après READY ; deux caméras dont une saine ; vérification cooldown/plafond et STOP. Répéter ou prolonger si l’incident historique survient plus tard | Une reconnexion seule, pongs reçus, nouveau token seul, ou le résultat de 3,4 s d’un unique incident |

Les durées sont des seuils d’acceptation proposés, pas une garantie universelle. Toute limite restante doit apparaître dans les notes de version ; aucune clôture groupée des trois issues sur la seule CI.

## 8. Passage de relais à l’agent d’implémentation

**Agent recommandé : Codex `gpt-6.2-astra`, raisonnement `high`**, disponible dans cette session et utilisé pour les revues du cycle de vie et de la négociation. Commencer par les lots 1 et 2, faire reviewer avant de passer au lot 3 ; ne pas paralléliser des modifications du même `webrtc_handler.py`/`websocket/__init__.py`. Une revue indépendante `gpt-6.2-sol` est adaptée aux tests HLS/HTTP et au contrôle de périmètre. Ce choix repose sur les avis obtenus ici, pas sur un benchmark de modèles.

Consigne à transmettre :

> Lis AGENTS.md et ce plan, puis confirme la base Git effective. Implémente un lot à la fois, tests rouges d’abord, en gardant les contrats de session et la priorité du STOP. Vérifie tous les appelants, garde les erreurs/annulations idempotentes, fais reviewer chaque lot et exécute la suite complète à la fin. Ne ferme pas #302 sans preuve FHD réelle, n’attribue pas #305 à OAuth sans mesure. Pas de commit, push, commentaire GitHub ou publication sans autorisation correspondante. Signale les choix encore soumis à revue (durée cible HLS, bornes du recyclage), sans ajouter d’options utilisateur spéculatives.

**Décisions fixées pour le relais :** cible HLS 2 s et rejet à EXTINF sérialisé >=2,500 s ; délai READY 15 s ; report de récupération globale 120 s sans interrompre une caméra encore saine ; cooldown 300 s et maximum deux reconstructions automatiques par heure, persistants et partagés. Ces valeurs sont des choix d’implémentation à éprouver, pas des constantes du protocole Somfy. En cas de divergence motivée par les mesures terrain, conserver les tests de contrat et documenter la décision avant d’élargir le diff.
