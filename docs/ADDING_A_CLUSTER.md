# Adding kubesupport to another cluster

kubesupport already runs in one cluster and you want it in a second one (or a third). This page is the short path: what you reuse, what has to be new, and the steps in order. Each step points to the part of [INSTALLATION.md](INSTALLATION.md) that has the details and screenshots-in-words.

**The rule to remember:** one kubesupport per cluster. A kubesupport pod only sees the cluster it runs in, and each cluster gets its own bot name in Teams.

> **Where to run the commands:** everything below is **bash**. On Windows, use **Git Bash**. Replace every `<…>` placeholder with your value.

---

## 1. How several clusters fit together

```mermaid
flowchart LR
    subgraph teams["Microsoft Teams (one team)"]
        bot1["@kubesupport"]
        bot2["@kubesupport-prod"]
        chan["Alert and answer channels"]
    end
    subgraph cf["Cloudflare (one account, one domain)"]
        h1["first hostname<br/>tunnel 1"]
        h2["new hostname<br/>tunnel 2"]
    end
    subgraph c1["Cluster 1"]
        k1["kubesupport pod"]
    end
    subgraph c2["Cluster 2"]
        k2["kubesupport pod"]
    end
    bot1 --> h1 --> k1
    bot2 --> h2 --> k2
    k1 -- "cards with the cluster name" --> chan
    k2 -- "cards with the cluster name" --> chan
```

- A question goes from the bot you mention, through that cluster's hostname and tunnel, to that cluster's kubesupport.
- Alerts, activity cards and answers go from each kubesupport straight to Teams. They can all land in the same channels, because every card shows the cluster name in its banner.

---

## 2. What is shared and what is new

| Item | For the new cluster | Why |
|---|---|---|
| Docker image | **Shared.** Same image everywhere. | Nothing in the image is cluster-specific. In production, pin a `sha-…` tag instead of `:latest`. |
| This repository | **Shared**, plus one settings file per cluster (Step 3). | The ConfigMap values differ per cluster. |
| Cloudflare account and domain | **Shared.** | One zone can hold any number of hostnames. |
| Cloudflare tunnel and its token | **New.** | A tunnel sends each request to any of its connectors. Two clusters on one tunnel means a question lands in a random cluster. |
| Public hostname | **New**, in the same domain. | Each tunnel routes one hostname to its cluster. |
| Cloudflare firewall and rate limit rules | **Extend** them to the new hostname. | Otherwise the new hostname is open to everything, not only `POST /teams/webhook`. |
| Teams team and channels | **Shared**, or separate channels if you want production apart. | Cards carry the cluster name. |
| Workflows URLs for alerts and answers | **Can be shared.** | Same reason. Use the same answers workflow only if both bots live in that channel. |
| Teams outgoing webhook (the bot name) and its security token | **New.** | An outgoing webhook has exactly one callback URL. |
| Secret `kubesupport-secrets` | **New**, with its own `AGENT_API_KEY`. | A leaked key should open one cluster, not all. |
| AI provider key | Can be shared. A separate key per cluster is better. | You can revoke one and see each cluster's cost. |
| Activity webhook certificate | **New** (the script makes it). | It is created inside each cluster. |

---

## 3. Before you start

Write these down for the new cluster:

| # | Value | Example |
|---|---|---|
| N1 | EKS cluster name and region | `prod-eks`, `eu-west-1` |
| N2 | Short name for files and for kubectl | `prod` |
| N3 | Name shown on every card (`CLUSTER_NAME`) | `Cashier-Prod` |
| N4 | Public hostname for questions | `prod.example.com` |
| N5 | Bot name people will @mention | `kubesupport-prod` |

Collected on the way, and as secret as passwords: the outgoing webhook's security token (Step 4) and the tunnel token (Step 6).

---

## 4. Steps

### Step 1. Point kubectl at the new cluster

```bash
aws eks update-kubeconfig --region <region> --name <N1> --alias <N2>
kubectl config use-context <N2>
kubectl config current-context      # → <N2>
kubectl get nodes
```

**Check:** the nodes listed are the new cluster's.

> **Every kubectl command acts on the current context.** With two clusters on one PC this is the easiest mistake to make. Run `kubectl config current-context` before every `apply`, `delete` and before `webhook-cert.sh`.

### Step 2. Check the cluster is ready

The same checks as the first time ([INSTALLATION.md, Step 3](INSTALLATION.md#step-3--connect-to-the-eks-cluster-and-check-its-ready)):

```bash
kubectl auth can-i create clusterrolebindings        # → yes
kubectl version                                       # server 1.28 or newer (the activity webhook needs it)
kubectl -n kube-system get daemonset aws-node -o yaml | grep -e "--enable-network-policy"   # → --enable-network-policy=true
```

- Nodes must be able to pull from Docker Hub (Step 3.3 there).
- Network policies should be enforced (Step 3.4 there).
- For activity cards, the EKS control plane must reach the pod on port 8443. Managed node groups that use the cluster security group allow this.

### Step 3. Make a settings file for this cluster

`deploy/deployment.yaml` holds one cluster's settings, so keep one copy per cluster:

```bash
cp deploy/deployment.yaml deploy/deployment.<N2>.yaml
```

Edit the ConfigMap in the copy. These usually differ:

| Setting | Set to |
|---|---|
| `CLUSTER_NAME` | N3. It is on every card, so it must be different from the other cluster's. |
| `LLM_PROVIDER`, `LLM_MODEL` | The provider whose key you will put in this cluster's Secret. |
| `TEAMS_TENANT_ID` | The same tenant as before. |
| `TEAMS_ALLOWED_USER_IDS` | Who may ask this cluster. Often a shorter list for production. |
| `MAX_LLM_RCA_PER_HOUR`, `ALERT_COOLDOWN_MINUTES` | Your choice for this cluster. |
| the `image:` line of the Deployment | For production, a pinned `sha-…` tag. |

Everything else can stay as it is ([all settings](CONFIGURATION_REFERENCE.md)).

> When a later version changes `deploy/deployment.yaml` (a new setting, a changed permission), make the same change in each copy. `git diff <old>..<new> -- deploy/deployment.yaml` shows what moved.

### Step 4. Teams: a bot for this cluster

Create a second outgoing webhook in the same team ([INSTALLATION.md, Step 4.3](INSTALLATION.md#43-the-outgoing-webhook-questions--t3)):

| Field | Value |
|---|---|
| Name | N5 |
| Callback URL | `https://<N4>/teams/webhook` |
| Description | `kubesupport for <N1>` |

Copy the **security token**. Teams shows it once; if you lose it, delete the webhook and create it again.

For alerts and answers, either reuse the Workflows URLs of the first cluster, or create new workflows for other channels ([Steps 4.1 to 4.4](INSTALLATION.md#41-alerts-to-your-chat--t1)).

### Step 5. Secrets for this cluster

```bash
cp deploy/secrets.example.yaml deploy/secrets.<N2>.yaml
```

Fill in the copy. `deploy/secrets.*.yaml` is in `.gitignore`, so it can't be committed.

| Key | Value for the new cluster |
|---|---|
| `LLM_API_KEY` | The AI provider's key |
| `AGENT_API_KEY` | A new random string: `openssl rand -hex 16` |
| `TEAMS_ALERT_WEBHOOK_URLS` | The alert Workflows URL(s), shared or new |
| `TEAMS_REPLY_WEBHOOK_URL` | The answers Workflows URL, shared or new |
| `TEAMS_OUTGOING_WEBHOOK_SECRET` | The security token from Step 4, **not** the first cluster's |
| `TUNNEL_TOKEN` (second block of the file) | The token from Step 6 |

### Step 6. Cloudflare: a tunnel and hostname for this cluster

1. **Tunnel.** Create a new tunnel named `kubesupport-<N1>` and copy only its token ([INSTALLATION.md, Step 8.1](INSTALLATION.md#81-create-the-tunnel--c1)). Put it in `TUNNEL_TOKEN` in the secrets file.
2. **Route.** In that tunnel, add a published application route ([Step 8.2](INSTALLATION.md#82-route-w5-to-kubesupport)): hostname N4, service `http://kubesupport-teams.kubesupport.svc.cluster.local`.
3. **Firewall rule.** Change the existing custom rule so it covers both hostnames ([Step 8.3](INSTALLATION.md#83-cloudflare-firewall-rules-for-w5)); action stays **Block**:

```text
(http.host in {"<first hostname>" "<N4>"} and not (http.request.method eq "POST" and http.request.uri.path eq "/teams/webhook"))
```

4. **Rate limit rule.** Change its match the same way:

```text
http.host in {"<first hostname>" "<N4>"}
```

### Step 7. Deploy

Check the context once more, then:

```bash
kubectl config current-context                        # → <N2>
kubectl create namespace kubesupport
kubectl apply -f deploy/secrets.<N2>.yaml
kubectl apply -f deploy/deployment.<N2>.yaml
kubectl apply -f deploy/cloudflare-tunnel.yaml
bash deploy/webhook-cert.sh                           # activity cards; also restarts kubesupport
```

**Check:**

```bash
kubectl -n kubesupport get pods      # kubesupport-… 1/1 Running, two kubesupport-tunnel-… Running
```

A **"kubesupport started"** card arrives in Teams with N3 under the title, and the tunnel shows **Healthy** in the Cloudflare dashboard.

### Step 8. Test

```bash
curl -i -X POST https://<N4>/teams/webhook     # → 401: reached kubesupport, refused without a Teams signature
curl -i https://<N4>/alerts/status             # → 403: blocked by Cloudflare
```

In Teams, in a standard channel of the team:

1. `@<N5> help`: the command list appears in the thread within seconds.
2. `@<N5> status`: this cluster's open incidents.
3. `@<N5> is anything unhealthy in <namespace>?`: "Looking into it…", then an answer card with N3 under its title.
4. Mention the first cluster's bot with `status`: it still answers for the first cluster.

Then the full test from the first install, against the new cluster: a test alert, a real incident, and a `kubectl` action that shows up as an activity card ([INSTALLATION.md, Step 9](INSTALLATION.md#step-9--test-end-to-end)).

Once it works, delete `deploy/secrets.<N2>.yaml` or move it to your password manager.

---

## 5. Living with several clusters

| Task | How |
|---|---|
| Roll out a new image | Restart kubesupport in each cluster: `kubectl --context <name> -n kubesupport rollout restart deploy/kubesupport` |
| Change a setting | Edit that cluster's `deploy/deployment.<name>.yaml`, switch to its context, apply, restart |
| Change a secret | Per cluster ([OPERATIONS.md](OPERATIONS.md#day-to-day)) |
| Tell which cluster sent a card | The cluster name is under the title of every card |
| Ask a cluster a question | Mention that cluster's bot name |
| Remove a cluster | Uninstall as in [OPERATIONS.md](OPERATIONS.md#day-to-day) with that cluster's context. Then delete its tunnel in Cloudflare, take its hostname out of the two rules, and delete its outgoing webhook in Teams. |

---

## 6. What usually goes wrong

| Symptom | Cause and fix |
|---|---|
| The new bot answers with the first cluster's data | Its callback URL points at the first hostname. Delete that outgoing webhook, create it again with `https://<N4>/teams/webhook`, and put its new token in this cluster's Secret. |
| "Sorry, there was a problem…" when mentioning the new bot | The Secret holds the first cluster's webhook token (log: `Rejected /teams/webhook call…`), the firewall rule doesn't include N4, or the tunnel isn't Healthy. `curl -i -X POST https://<N4>/teams/webhook` should give 401. |
| A question is answered by a different cluster each time | Both clusters run the same tunnel token. Create a separate tunnel for the new cluster and apply its token. |
| Cards from the new cluster show the old cluster's name | `CLUSTER_NAME` wasn't changed in the copied settings file. |
| Something was applied to the wrong cluster | The kubectl context. Switch to the cluster that got it by mistake and remove it with `kubectl delete -f <the same file>`. Never run `delete -f deploy/deployment.yaml` on a cluster where kubesupport should stay. |
| No activity cards from the new cluster | `webhook-cert.sh` wasn't run with the new context, or the control plane can't reach port 8443 ([INSTALLATION.md, Step 7b](INSTALLATION.md#7b1-run-the-setup-script)). |
| No alerts from the new cluster | `TEAMS_ALERT_WEBHOOK_URLS` is empty in its Secret. `/alerts/status` (port-forward) shows `alert_targets: []`. |

---

## Checklist

- [ ] kubectl context for the new cluster created and checked
- [ ] Cluster checks pass (permissions, Kubernetes 1.28+, image pull, network policies)
- [ ] `deploy/deployment.<name>.yaml` copied and edited: `CLUSTER_NAME`, AI provider, allowed users, image tag
- [ ] New outgoing webhook in Teams, callback `https://<N4>/teams/webhook`, token saved
- [ ] `deploy/secrets.<name>.yaml` filled in with this cluster's tokens and a new `AGENT_API_KEY`
- [ ] New Cloudflare tunnel and route for N4; firewall and rate limit rules cover both hostnames
- [ ] Applied: namespace, secrets, deployment, tunnel; `webhook-cert.sh` run
- [ ] "kubesupport started" card shows the new cluster name; `curl` gives 401 and 403; the new bot answers; the first bot still answers for the first cluster
- [ ] Filled-in secrets file deleted or stored safely
