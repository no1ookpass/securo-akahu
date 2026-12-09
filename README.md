# Securo - second instance (business)

The software business's books, separate from the household instance at
`money.hmg.co.nz`.

- **App**: https://hmgsoftware.money.hmg.co.nz, nginx -> 172.17.0.1:3012
- **Code**: shared checkout at `../securo` (one `git pull` updates both)
- **Compose definition**: `../securo/docker-compose.yml`, included by
  `compose.yaml` here, run as project `securo-business`
- **Its own**: `securo-business_pgdata`, `securo-business_attachments`,
  `securo-business_plugins`, the networks, and the secrets in `.env`
- **Akahu**: the same Personal App tokens as the household instance, with the
  plugin's *Only these accounts* set, so only the business accounts arrive

## Everyday commands

```bash
cd ~/docker/securo-business
docker compose up -d                 # start / apply an .env change
docker compose run --rm migrate      # after a git pull brings a migration
docker compose restart celery-worker # the worker does not hot reload
docker compose logs -f backend
docker compose down                  # stop; volumes stay
```

`docker compose` here reads `.env` in this directory. Nothing else on the host
should point at these ports.
