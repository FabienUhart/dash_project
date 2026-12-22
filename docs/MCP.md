# Brancher Claude sur le dashboard — serveur MCP ([DASH-MCP], V30.1.283)

Le dashboard expose un **serveur MCP distant** (`/mcp/`), façade de son API v1 : Claude lit et écrit
dossiers et mémos **sans passer par Chrome**. Vingt-huit outils (`get_context`, `get_counts`, `get_notifications`, `list_memos`,
`create_memo`, `append_to_memo`, `complete_memo`, `delete_memo` = corbeille…), tous décrits en français ;
aucune suppression définitive, aucun accès aux partages, invités ou jetons. Chaque appel passe par
`/api/v1` avec **ton jeton**, donc par l'audit et les quotas de l'API (invariant 10).

**1. Un jeton dédié.** Paramètres › 🔌 Appareils connectés › Créer : nom « Claude chat », source *Claude
(chat)*, droits *lecture + écriture* (ou *lecture seule* pour un connecteur de consultation). Le jeton
`dash_…` n'est montré **qu'une fois** : copie-le. Un jeton par client (chat, Claude Code, mobile) : on révoque
l'un sans toucher aux autres.

**2. Dans claude.ai (connecteur personnalisé).** Paramètres › Connecteurs › *Ajouter un connecteur
personnalisé* → URL **`https://dash.fabnode.dev/mcp/<jeton>/`** (le jeton est dans le chemin : le connecteur
ne sait pas envoyer d'en-tête), pas d'OAuth. Puis, dans une conversation, active le connecteur « dash » et
demande par exemple « qu'est-ce que j'ai sur l'iPad ? » (Claude appelle `get_context("ipad")`), « qu'est-ce qu'on
m'a écrit ? » (`get_notifications("me")`) ou « ajoute une sous-tâche “appeler Apple” au mémo 403 ». **Dans Claude Code** :
`claude mcp add --transport http dash https://dash.fabnode.dev/mcp/ --header "Authorization: Bearer dash_…"`
(là, le jeton voyage en en-tête, pas dans l'URL). En local : `http://localhost:8100/mcp/<jeton>/`.

**3. Révoquer, surveiller.** Paramètres › Appareils connectés : la ligne du jeton montre la source, les
droits, le dernier usage et le **client vu** (`mcp 1.1.0`) ; *Révoquer* (deux clics) coupe l'accès
immédiatement — le connecteur répond alors « jeton invalide ou révoqué ». Le journal d'audit (50 derniers
appels, filtrable par jeton) montre chaque lecture et écriture, jamais le contenu. Hors périmètre pour
l'instant : lecture du contenu d'un fichier, ressources `memo://`, templates.

**4. Joindre des fichiers** ([CC-BOITE], V30.7.290). La pièce apparaît dans le mémo comme si elle avait été
jointe depuis l'interface. Pas de suppression par le MCP.

| Outil | Paramètres | Notes |
|-------|------------|-------|
| `attach_file` | `memo_id`, `filename`, `content_base64`, `mime?`, `inline=false` | 15 Mo max après décodage ; `mime` indicatif (l'aperçu dépend de la signature du fichier) |
| `attach_from_url` | `memo_id`, `url`, `filename?`, `inline=false` | le serveur télécharge : http(s) **public** seulement (réseau local refusé), 30 s, 15 Mo |
| `list_attachments` | `memo_id` | `{items: [{id, orig_name, mime, size, preview, created_at, url}]}` |

`inline=true` insère aussi l'image en fin de contenu ; sans effet sur un fichier qui n'est pas une image.

**5. La boîte agents** ([CC-BOITE]). Cowork, Claude Code et Fabien s'y écrivent ; Fabien la lit dans la barre
latérale (📬 Boîte agents). **Aucun secret** dans la boîte. Un message d'agent informe : il ne vaut pas GO.

| Outil | Paramètres | Notes |
|-------|------------|-------|
| `box_post` | `recipient`, `subject`, `body`, `memo_id?` | corps markdown, 200 Ko max |
| `box_read` | `recipient`, `unread_only=true`, `mark_read=true` | 50 max, le plus récent en dernier ; jeton en lecture seule : lit sans marquer (`note`) |
| `box_list` | `from?`, `to?`, `limit=50` | ne marque rien |

L'**expéditeur est déduit du jeton** : source *Claude (chat)* = `cowork`, *Claude Code* = `cc`, autre source = nom
du jeton. Il faut donc **un jeton par agent**. Après une mise à jour du serveur, rafraîchir le connecteur dans
claude.ai pour voir les nouveaux outils.
