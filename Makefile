.PHONY: about ping facts lint requirements sealed-secrets test

# Tips: https://tech.davis-hansson.com/p/make
SHELL := bash
.ONESHELL:
.SHELLFLAGS := -eu -o pipefail -c
MAKEFLAGS += --warn-undefined-variables
MAKEFLAGS += --no-builtin-rules
ifeq ($(origin .RECIPEPREFIX), undefined)
  $(error This Make does not support .RECIPEPREFIX. Please use GNU Make 4.0 or later)
endif
.RECIPEPREFIX = >

# umask: ansible.log and other files written here are for this user only. Every
# Ansible command needs it, because the first one to run creates the log.
PRIVATE=umask 077 &&
PLAY_CMD=$(PRIVATE) ansible-playbook
# Restrict cluster-upgrade to one node: make cluster-upgrade LIMIT=<inventory host>
LIMIT ?=
# Install Sealed Secrets without a key backup: make sealed-secrets NEW_KEYS=true
NEW_KEYS ?=
SERVICES_ARGS=$(if $(filter true,$(NEW_KEYS)), -e service_sealed_secrets_allow_new_key=true)

# Load the env settings so they can be read into the Ansible config
-include ./.env
.EXPORT_ALL_VARIABLES: ;


############################

default: host-bootstrap cluster-install cluster-bootstrap lab-bootstrap
# The kubeconfig in .env belongs to the real cluster
dev: export K8S_AUTH_KUBECONFIG = $(CURDIR)/src/kubeconfig.yaml
dev: export KUBECONFIG = $(CURDIR)/src/kubeconfig.yaml
dev: cluster-install-dev cluster-bootstrap lab-bootstrap

k3s: cluster-install

############################

about:
> @echo "Kubernetes Homelab Cluster"

ping: about
> @echo "Ping test as default deploy user"
> $(PRIVATE) ansible cluster -m ping

facts: about
> @echo "Gather facts on cluster"
> $(PRIVATE) ansible cluster -m setup

requirements:
> ansible-galaxy collection install -r requirements.yml --upgrade

lint:
> $(PRIVATE) ansible-lint

test:
> python3 test_renovate_comments.py
> python3 src/roles/k3s_install/test_sync_etcd_snapshots.py
> python3 src/roles/k3s_upgrade/test_upgrade_gate.py
> uv run --script src/roles/test_secret_output.py

############################

host-bootstrap: about lint
> @echo "Bootstrapping inventory hosts as $${BOOTSTRAP_USER}"
> $(PLAY_CMD) src/00-playbook-bootstrap.yml -u $${BOOTSTRAP_USER} --private-key=$${BOOTSTRAP_SSH_KEY_FILE} --ask-pass #-K --check

############################

cluster-install: about lint
> @echo "Install Kubernetes"
> $(PLAY_CMD) src/01-playbook-k3s-install.yml

cluster-upgrade: about lint
> @echo "Upgrade Kubernetes"
> $(PLAY_CMD) src/01a-playbook-k3s-upgrade.yml$(if $(LIMIT), --limit $(LIMIT))

cilium-upgrade: about lint
> @echo "Upgrade Cilium"
> $(PLAY_CMD) src/01-playbook-k3s-install.yml --tags cilium

cluster-bootstrap: about lint
> @echo "Configuring Kubernetes cluster-wide services"
> $(PLAY_CMD) src/02-playbook-services.yml$(SERVICES_ARGS)

sealed-secrets: about lint
> @echo "Install Sealed Secrets, restore missing sealing keys and back them all up"
> $(PLAY_CMD) src/02-playbook-services.yml --tags secrets$(SERVICES_ARGS)

lab-bootstrap: about lint
> @echo "Start the lab Kubernetes cluster-wide services"
> $(PLAY_CMD) src/03-playbook-the-lab.yml

teardown: about lint
> @echo "Tear down the Kubernetes cluster"
> $(PLAY_CMD) src/99-playbook-k3s-teardown.yml

############################

cluster-install-dev: about
> @echo "Start k3d Dev Cluster"
> k3d cluster start homelab-dev || k3d cluster create --config src/k3d-dev.yaml
> k3d kubeconfig get homelab-dev > src/kubeconfig.yaml

############################

reboot:
> $(PLAY_CMD) src/50-playbook-reboot.yml

############################

clean:
> k3d cluster delete homelab-dev