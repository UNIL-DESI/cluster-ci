# Résilience du Streaming de Logs Multi-PC et Reconnexion Automatique

Ce document décrit le mécanisme de streaming de logs en direct depuis les workers distants du cluster vers un ou plusieurs terminaux chercheurs **hors VPN**, avec tolérance aux coupures réseau, reprise depuis un autre PC et garantie zéro-fuite en mode `--local`.

## 1. Pourquoi GitHub Actions ne suffit pas pour les logs en direct

GitHub Actions (`gh run view --log`) ne publie les logs d'un job **qu'une fois l'exécution complètement terminée**. Un job long ou bloqué reste donc totalement aveugle via GitHub tant qu'il tourne. Cluster-CI conserve et fait évoluer son **tunnel secondaire `ppng.io`** pour les runs GitOps (hors VPN), tandis que les runs `--local` lisent exclusivement `GET /job_logs/<job_id>?offset=` sur le Headnode local (zéro trafic externe ni `ppng.io`).

## 2. Architecture du Relais Multi-PC (`src/runner/log_stream_relay.py`)

En mode délégation GHA (`src/runner/run_research_pipeline.sh`), `submit_job.py` écrit en continu sa sortie dans un fichier temporaire `/tmp/cluster_job_${CALLER_COMMIT_SHA}.log` (via `tee`), tandis que le démon Python stdlib **`src/runner/log_stream_relay.py`** expose deux canaux HTTPS complémentaires sur `ppng.io` :

1. **Canal de contrôle multi-PC (`cluster-ci-ctl-<sha>`) — Reprise instantanée & multi-terminaux** :
   - Le relais écoute en boucle `GET https://ppng.io/cluster-ci-ctl-<sha>` (`--max-time 60`).
   - Lorsqu'un client (`cluster-run`, `cluster-run --resilient`, `cluster-run attach` ou `cluster-run jobs`) démarre, se reconnecte ou attache depuis un **autre PC hors VPN**, il génère un identifiant éphémère `<sid>` et envoie un `POST` JSON `{"session": "<sid>", "offset": <octets>}`.
   - Le relais lance immédiatement un thread dédié qui streame le fichier de logs depuis `offset` (en préservant les 4 premiers Ko d'en-tête avec le `job_id` puis les derniers 512 Ko si le log dépasse 2 Mo) vers **`POST https://ppng.io/cluster-ci-log-<sha>-<sid>`**.
   - Plusieurs PC peuvent suivre le même run **simultanément**, et un crash/changement de Wi-Fi sur le PC A ne bloque jamais le PC B (zéro verrouillage par socket TCP zombie).
2. **Canal primaire rétrocompatible (`cluster-ci-log-<sha>`)** :
   - Maintenu en parallèle dans une boucle qui redémarre proprement à chaque déconnexion client (~0,6 s après fermeture du `GET`), assurant une compatibilité descendante totale avec les anciens clients `cluster-run`.

```text
[submit_job.py] ---> [LOG_FILE] ---> [log_stream_relay.py]
                                        ├── GET /cluster-ci-ctl-<sha>  <--- POST {session, offset} (PC A / PC B)
                                        │     └── POST /cluster-ci-log-<sha>-<sid> ---> GET (PC A / PC B, live + ♥ <offset>)
                                        └── POST /cluster-ci-log-<sha> (boucle rétrocompatible) ---> GET (ancien client)
```

## 3. Heartbeats avec Offset Exact et Watchdog Client (60 s)

- **Serveur (`log_stream_relay.py`)** :
  - Émet un marqueur `♥ <byte_offset>\n` dès la fin du rattrapage initial puis toutes les 10 secondes d'inactivité (sans jamais polluer `LOG_FILE`).
  - Sur `SIGTERM` en fin de job, draine intégralement les derniers octets écrits dans `LOG_FILE` vers tous les clients connectés (jusqu'à 2,5 s) avant fermeture, évitant toute troncature des dernières lignes.
- **Client (`src/cluster/cluster_run.py`)** :
  - Filtre silencieusement `♥` et `♥ <byte_offset>`, mémorise `server_byte_offset`, et réinitialise son horloge d'activité.
  - **Watchdog 60 s** : si aucune donnée ni heartbeat n'arrive pendant 60 s une fois connecté (coupure Wi-Fi silencieuse, mise en veille/réveil d'ordinateur portable), le client termine le `curl` figé et négocie instantanément une nouvelle session sur `cluster-ci-ctl-<sha>` en passant `offset = server_byte_offset`, reprenant au point exact avec déduplication fine des éventuelles dernières lignes.
  - Si le serveur tourne encore sur une ancienne version sans `log_stream_relay.py`, le handshake `ctl` expire proprement (8 s) et bascule automatiquement sur le canal hérité `cluster-ci-log-<sha>`.
