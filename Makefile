SERVICE := hdmi-player
PORT    := 8092
# The uid the player runs as in the image (Dockerfile); ./data must belong to it.
PLAYER_UID := 1000
# PLAYER_GPU=nvidia in player.env (or make start GPU=nvidia) adds the nvidia runtime override.
GPU     ?= $(shell sed -n "s/^PLAYER_GPU=[\"' ]*\([a-z]*\).*/\1/p" player.env 2>/dev/null)
# Audio passthrough is added when the host has /dev/snd; PLAYER_AUDIO=0 in player.env turns it off.
AUDIO   ?= $(shell sed -n "s/^PLAYER_AUDIO=[\"' ]*\([0-9]*\).*/\1/p" player.env 2>/dev/null)
FILES   := -f compose.yaml $(if $(filter nvidia,$(GPU)),-f compose.nvidia.yaml) $(if $(and $(wildcard /dev/snd),$(filter-out 0,$(or $(AUDIO),1))),-f compose.audio.yaml)
COMPOSE := docker compose --env-file player.env $(FILES)
# The remote targets run over ssh on this host, in this checkout.
HOST ?= proxmox-hdmi-player
DIR  ?= ~/proxmox-hdmi-player

.DEFAULT_GOAL := help
.PHONY: help generate-token get-token build start stop restart logs ps shell url update test check-gpu check-audio deploy remote-logs remote-ps

help: ## List the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

generate-token: ## Write a new token to player.env, keeping other settings (run start again to apply it)
	@umask 077; { grep -sv '^PLAYER_TOKEN=' player.env; printf 'PLAYER_TOKEN=%s\n' "$$(openssl rand -hex 24)"; } > player.env.new
	@mv player.env.new player.env
	@echo "new token written to player.env"

get-token: ## Print the web page token
	@test -f player.env || { echo "no player.env: run make generate-token" >&2; exit 1; }
	@sed -n 's/^PLAYER_TOKEN=//p' player.env

build: ## Build the image
	$(COMPOSE) build

start: ## Build if needed and start the player in the background
	@test -f player.env || { echo "no player.env: run make generate-token" >&2; exit 1; }
	mkdir -p data
	@if [ "$$(id -u)" = 0 ]; then chown -R $(PLAYER_UID):$(PLAYER_UID) data; fi
	@if [ -n "$$(find data ! -uid $(PLAYER_UID) -print -quit)" ]; then echo "data/ must be owned by uid $(PLAYER_UID), the player's user: run sudo chown -R $(PLAYER_UID):$(PLAYER_UID) data" >&2; exit 1; fi
	$(COMPOSE) up -d --build

stop: ## Stop and remove the container
	$(COMPOSE) down

restart: ## Restart the container without rebuilding
	$(COMPOSE) restart $(SERVICE)

logs: ## Follow the container logs
	$(COMPOSE) logs -f --tail=100 $(SERVICE)

ps: ## Show the container status
	$(COMPOSE) ps

shell: ## Open a shell in the running container
	$(COMPOSE) exec $(SERVICE) sh

url: ## Print the web page address
	@echo "http://$$(hostname -I | awk '{print $$1}'):$(PORT)/"

update: ## Pull the latest code and start it
	git pull --ff-only
	$(MAKE) start

test: ## Run the unit tests
	python3 -m unittest discover -s tests

check-gpu: ## List /dev/dri and run vainfo on each render node in the running container
	$(COMPOSE) exec $(SERVICE) sh -c 'ls -l /dev/dri; for d in /dev/dri/renderD*; do echo "== $$d"; vainfo --display drm --device $$d 2>&1 | head -20; done'

check-audio: ## List the ALSA playback devices and HDMI jack state in the running container
	$(COMPOSE) exec $(SERVICE) sh -c 'ls -l /dev/snd; aplay -l; for c in /dev/snd/controlC*; do n=$${c##*C}; echo "== card $$n"; amixer -c $$n contents | grep -A2 Jack; done; true'

deploy: ## From a workstation: pull and start on the player host (HOST=proxmox-hdmi-player)
	ssh $(HOST) 'cd $(DIR) && make update'

remote-logs: ## From a workstation: follow the logs on the player host (HOST=...)
	ssh -t $(HOST) 'cd $(DIR) && make logs'

remote-ps: ## From a workstation: show the container status on the player host (HOST=...)
	ssh $(HOST) 'cd $(DIR) && make ps'
