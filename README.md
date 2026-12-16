# Dataplatform-SnowflakeEMEA-Admin — scripts partagés de la pipeline Snowflake

Ce dépôt héberge uniquement la **logique** de lint et de déploiement,
mutualisée entre dépôts clients : `scripts/lint_sql.py`,
`scripts/deploy_snowflake.py`, `scripts/ordering.py`. Il n'y a ici **ni
workflow, ni Environment, ni secret Snowflake**. Le workflow GitHub
Actions complet, les Environments `QUA`/`PRD` et leurs secrets vivent dans
le dépôt qui porte le code SQL à déployer, par exemple
**[amine-ds/Dataplatform-SnowflakeEMEA](https://github.com/amine-ds/Dataplatform-SnowflakeEMEA)**.

## 1. Pourquoi deux dépôts, et comment ils communiquent

- `Dataplatform-SnowflakeEMEA` contient le code SQL (zones à la racine, voir
  `pipeline-zones.json`), les 3 branches longues `DEV`/`QUA`/`PRD`, **et**
  le fichier `.github/workflows/snowflake-cicd.yml` complet (lint +
  déploiement), avec les Environments `QUA`/`PRD` (secrets + validation
  obligatoire sur `PRD`) configurés dans ce même dépôt.
- `Dataplatform-SnowflakeEMEA-Admin` (ce dépôt) ne contient que les scripts Python ci-dessus,
  sans aucun secret. Chaque job de `Dataplatform-SnowflakeEMEA` les récupère via un
  second `actions/checkout@v6` (`repository: amine-ds/Dataplatform-SnowflakeEMEA-Admin`,
  `path: _admin`), à côté du checkout normal qui apporte les fichiers SQL,
  puis exécute `_admin/scripts/lint_sql.py` / `_admin/scripts/deploy_snowflake.py`
  contre ces fichiers.
- **Pourquoi pas un reusable workflow (`workflow_call`) hébergé ici, comme
  essayé un temps ?** Un job défini dans un reusable workflow qui référence
  `environment:` ne reçoit **pas automatiquement** les secrets de cet
  Environment quand il est appelé depuis un autre dépôt via `uses:` : le
  dépôt appelant doit explicitement transmettre chaque secret, sinon ils
  résolvent en chaîne vide, sans erreur visible dans les logs
  (c'est documenté par GitHub : "the caller workflow must still pass the
  secret... the secret resolves to an empty string... the workflow run
  doesn't show an error"). Comme ce dépôt n'a par construction accès à
  aucun secret Snowflake, il n'y avait rien à transmettre — d'où le choix
  de garder un job normal dans `Dataplatform-SnowflakeEMEA`, avec son `environment:`
  propre, plutôt qu'un appel `uses:` vers `Dataplatform-SnowflakeEMEA-Admin`. Ce dépôt reste
  donc volontairement **scripts-only**, mutualisable tel quel par d'autres
  dépôts clients qui répliquent le même schéma de checkout.

## 2. Modèle de promotion par branches (côté Dataplatform-SnowflakeEMEA)

```
PRD ──(create branch TICKET-123)──> TICKET-123
                                        │
                                        ▼  (merge, aucune pipeline)
                                       DEV
                                        │
                                        ▼  (PR vers QUA : lint + déploiement
                                        │   automatique sur QUA, sans validation)
                                       QUA
                                        │
                                        ▼  (PR vers PRD : lint + déploiement
                                            sur PRD, validation manuelle requise)
                                       PRD
```

(Les noms de branches `DEV`/`QUA`/`PRD`, les Environments GitHub
`QUA`/`PRD` et les codes d'environnement Snowflake `QUA`/`PRD` sont trois
espaces de nommage distincts, choisis indépendamment, qui partagent ici
les mêmes libellés — voir la note en section 2 du README de
`Dataplatform-SnowflakeEMEA`.)

- Une branche de ticket est créée **depuis `PRD`** (jamais depuis `DEV` ou
  `QUA`), nommée généralement d'après le numéro de ticket.
- Merge dans `DEV` : **aucune pipeline ne se déclenche**. Le développeur a
  déjà testé manuellement sur son propre environnement DEV avant ce merge.
- PR vers `QUA` : lint automatique, puis déploiement automatique sur
  l'environnement Snowflake `QUA`, **sans validation manuelle**.
- PR vers `PRD` : lint automatique, puis déploiement sur `PRD`, bloqué
  tant qu'un reviewer n'a pas cliqué "Approve and deploy" sur l'Environment
  GitHub `PRD` (configuré dans ce dépôt, voir section 3).

Comme pour l'ancien modèle à une seule branche, le déploiement a lieu
**avant** le merge (sur la PR elle-même) : la PR reste ouverte le temps que
le déploiement qual (et, le cas échéant, prod) réussisse, avant d'être
mergée.

## 3. Mise en place

### 3.1 Comptes de service Snowflake

Deux comptes de service suffisent (aucun déploiement automatique ne va sur
DEV). Une seule base par environnement (`QUA`, `PRD`) ; les zones
(`BRZ`/`SLV`/`GLD`) sont des schémas à l'intérieur :

```sql
-- Compte QUAL : accès uniquement à la base QUA
CREATE USER SVC_CICD_QUAL
  RSA_PUBLIC_KEY = '<clé publique PEM>'
  DEFAULT_ROLE = ROLE_CICD_QUAL
  DEFAULT_WAREHOUSE = <NOM_WAREHOUSE_QUAL>
  MUST_CHANGE_PASSWORD = FALSE;

CREATE ROLE ROLE_CICD_QUAL;
GRANT USAGE ON WAREHOUSE <NOM_WAREHOUSE_QUAL> TO ROLE ROLE_CICD_QUAL;
GRANT ALL ON DATABASE QUA TO ROLE ROLE_CICD_QUAL;
GRANT ALL ON ALL SCHEMAS IN DATABASE QUA TO ROLE ROLE_CICD_QUAL;
GRANT ALL ON FUTURE SCHEMAS IN DATABASE QUA TO ROLE ROLE_CICD_QUAL;
GRANT ALL ON ALL TABLES IN DATABASE QUA TO ROLE ROLE_CICD_QUAL;
GRANT ALL ON FUTURE TABLES IN DATABASE QUA TO ROLE ROLE_CICD_QUAL;
GRANT ROLE ROLE_CICD_QUAL TO USER SVC_CICD_QUAL;

-- Compte PROD : accès uniquement à la base PRD
CREATE USER SVC_CICD_PROD
  RSA_PUBLIC_KEY = '<clé publique PEM>'
  DEFAULT_ROLE = ROLE_CICD_PROD
  DEFAULT_WAREHOUSE = <NOM_WAREHOUSE_PROD>
  MUST_CHANGE_PASSWORD = FALSE;

CREATE ROLE ROLE_CICD_PROD;
GRANT USAGE ON WAREHOUSE <NOM_WAREHOUSE_PROD> TO ROLE ROLE_CICD_PROD;
GRANT ALL ON DATABASE PRD TO ROLE ROLE_CICD_PROD;
GRANT ALL ON ALL SCHEMAS IN DATABASE PRD TO ROLE ROLE_CICD_PROD;
GRANT ALL ON FUTURE SCHEMAS IN DATABASE PRD TO ROLE ROLE_CICD_PROD;
GRANT ALL ON ALL TABLES IN DATABASE PRD TO ROLE ROLE_CICD_PROD;
GRANT ALL ON FUTURE TABLES IN DATABASE PRD TO ROLE ROLE_CICD_PROD;
GRANT ROLE ROLE_CICD_PROD TO USER SVC_CICD_PROD;
```

Génération de la paire de clés (à faire une fois, en local, jamais commitée) :

```bash
openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out rsa_key.p8 -nocrypt
openssl rsa -in rsa_key.p8 -pubout -out rsa_key.pub
```
`rsa_key.pub` (sans les en-têtes `-----BEGIN/END-----`) va dans
`RSA_PUBLIC_KEY` côté Snowflake ; `rsa_key.p8` va dans le secret GitHub
`SNOWFLAKE_PRIVATE_KEY`.

> Important : chaque rôle ne doit avoir **aucun droit** sur les objets de
> l'autre environnement (vérifier qu'aucun grant transverse n'existe, p. ex.
> sur un rôle public).

### 3.2 GitHub Environments — DANS LE DÉPÔT SQL (Dataplatform-SnowflakeEMEA), PAS ICI

`Settings > Environments` sur le dépôt qui porte le code SQL (ex.
`amine-ds/Dataplatform-SnowflakeEMEA`) — **pas** sur `Dataplatform-SnowflakeEMEA-Admin`, qui n'a accès à
aucun secret — → créer deux environnements, nommés **exactement**
`QUA` et `PRD` (en majuscules — GitHub ne fait pas de correspondance
insensible à la casse ; un nom différent, y compris une différence de
casse, fait créer un nouvel Environment vide à la volée, sans secret,
symptôme observé : "Secrets manquants" alors qu'ils sont bien configurés
ailleurs, sous un autre nom) :

**`QUA`**
- Pas de "Required reviewers" (déploiement automatique, sans validation).
- Environment secrets : `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER` (`SVC_CICD_QUAL`),
  `SNOWFLAKE_PRIVATE_KEY`, `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` (si clé
  chiffrée), `SNOWFLAKE_ROLE` (`ROLE_CICD_QUAL`), `SNOWFLAKE_WAREHOUSE`.

**`PRD`**
- **Required reviewers** : ajouter le ou les comptes GitHub des admins
  Snowflake habilités à valider le déploiement prod.
- Ne PAS utiliser "Deployment branches and tags" restreint à une branche :
  pour un job déclenché par une PR, la branche du run est
  `refs/pull/<n>/merge`, jamais `PRD` littéralement — cette restriction
  rejetterait tous les déploiements (piège déjà rencontré par le passé).
  Laisser "No restriction".
- Environment secrets : mêmes noms que ci-dessus, avec les valeurs du
  compte `SVC_CICD_PROD` / `ROLE_CICD_PROD`.

Ces noms d'Environment (`QUA`/`PRD`) doivent correspondre exactement, y
compris la casse, à ceux utilisés par l'expression `environment:` du job
`deploy` dans `.github/workflows/snowflake-cicd.yml` (dans
`Dataplatform-SnowflakeEMEA`, pas ici) — ils coïncident ici avec le nom
des branches Git (`QUA`/`PRD`) et les codes d'environnement Snowflake
(`QUA`/`PRD`) : trois espaces de nommage distincts qui partagent les
mêmes libellés dans ce dépôt client (voir la note en section 2).

### 3.3 Pour qu'un autre dépôt SQL utilise cette même pipeline mutualisée

Il lui suffit de copier `.github/workflows/snowflake-cicd.yml` depuis
`Dataplatform-SnowflakeEMEA` (le workflow pointe déjà vers
`amine-ds/Dataplatform-SnowflakeEMEA-Admin@main` pour les scripts, sans rien à changer de
ce côté), puis de créer **ses propres** Environments `QUA`/`PRD` avec
**ses propres** secrets Snowflake (comptes de service distincts par
client/dépôt — voir section 3.1). Seuls les scripts de ce dépôt
(`Dataplatform-SnowflakeEMEA-Admin`) sont partagés ; chaque dépôt SQL garde son propre
workflow, ses propres Environments et ses propres secrets.

## 4. Fonctionnement du lint (`scripts/lint_sql.py`)

Bloque la PR si un fichier `.sql` modifié contient :
- un `SELECT *` (hors `COUNT(*)`)
- pas de variable `vEnv` déclarée (l'environnement doit être piloté par
  variable, jamais codé en dur dans les `FROM`/`JOIN`)
- un nom de base en dur (`DEV`/`QUA`/`PRD` utilisé tel quel) ailleurs que
  dans la déclaration de la variable `vEnv` — une seule base par
  environnement, les zones (`BRZ`/`SLV`/`GLD`) sont des schémas à
  l'intérieur, pas des bases séparées
- un mot de passe ou une clé privée écrits en clair dans le script

Signale (sans bloquer) l'absence d'un en-tête de commentaire (Auteur /
Date / Description) : c'est une recommandation, affichée en `::warning::`
dans l'onglet *Files changed* et dans le résumé de la PR, mais qui ne fait
jamais échouer le job lint ni n'empêche un déploiement.

`DEV` et `QUA` sont tous deux acceptés par le lint dans un fichier
**committé** : le développeur committe la valeur sur laquelle il a testé
localement, peu importe laquelle des deux — seul `'PRD'` est bloqué — voir
section 5 — et le déploiement ne cible jamais DEV lui-même.

`vEnv` est la seule variable de session à déclarer dans le bloc `DECLARE`
(pas de `vSchema`/`vTable`/`vTableComplet` séparés) : `USE DATABASE
IDENTIFIER(:vEnv);` en début de bloc suffit à fixer la base, le schéma et
l'objet restent écrits en dur (ex. `CREATE OR REPLACE DYNAMIC TABLE
SILV.MA_TABLE`).

## 5. Fonctionnement du déploiement (`scripts/deploy_snowflake.py`)

Les scripts contiennent toujours une ligne `vEnv varchar := 'QUA'` ou
`vEnv varchar := 'DEV'` : ce sont les deux seules valeurs versionnées dans
le dépôt (même convention que pour le warehouse ci-dessous — le fichier
contient toujours une valeur non-prod), le lint bloque `'PRD'`
(`no-prod-venv-in-file`). **Le script de déploiement remplace cette valeur
en mémoire**, uniquement pour la requête envoyée à Snowflake, **à chaque
déploiement**, quelle que soit la valeur de départ dans le fichier (`QUA`
pour le job qual, `PRD` pour le job prod) — y compris si le fichier
committé porte `'DEV'`, qui n'est jamais une cible de déploiement
elle-même. Le remplacement n'est un no-op que dans le cas particulier où
la valeur du fichier est déjà strictement identique à la cible (ex.
fichier en `'QUA'`, déploiement vers QUA) — **le fichier dans le dépôt,
lui, ne change jamais**, quelle que soit la branche où on le regarde.

**Même principe pour les warehouses, avec une convention différente.** Les
tables dynamiques et les tasks référencent leur warehouse en dur
(`WAREHOUSE = ...`) : cette clause n'accepte pas une variable de session en
DDL, donc le nom reste toujours écrit en clair — mais **toujours préfixé
non-prod** (ex. `NP_COMPUTE_WH`, partagé par DEV et QUA), seule valeur
versionnée (lint `no-prod-warehouse-in-file`). Au déploiement, le script
retire **en mémoire uniquement** le préfixe `NP_` si la cible est `PRD`,
et laisse le nom tel quel si la cible est `QUA`.

Aucun des deux champs n'est jamais réécrit sur disque : un fichier donné a
donc toujours le même contenu, quelle que soit la branche où on le
regarde — pas de divergence possible entre branches à cause d'un
déploiement passé (ce n'était pas toujours le cas : une version antérieure
de cette pipeline réécrivait ces deux champs sur la branche de la PR après
chaque déploiement réussi, ce qui faisait paraître modifiés, dans les PR
suivantes, des fichiers que le ticket ne touchait pourtant pas réellement).

Chaque fichier `.sql` modifié par la PR est envoyé à Snowflake en une seule
requête (`cur.execute`), car les scripts sont des blocs anonymes
`DECLARE ... BEGIN ... END;` qui doivent être exécutés d'un bloc.

### Aperçu avant validation manuelle (`--dry-run`)

Le job `preview` du workflow (voir `Dataplatform-SnowflakeEMEA`) appelle
`deploy_snowflake.py --dry-run` : même calcul d'ordre et mêmes
substitutions vEnv/warehouse que pour un déploiement réel, même fichier de
déploiement regroupé publié comme artefact de la PR, mais **sans aucun
secret Snowflake requis et sans jamais contacter Snowflake**. Ce job n'a
volontairement pas d'`environment:` (donc pas de gate), ce qui lui permet
de tourner — et de publier son artefact — **avant** le job `deploy`, gate
compris : pour PRD, l'approbateur voit ainsi le SQL exact qui sera envoyé
avant de cliquer « Approve and deploy », au lieu de ne le découvrir
qu'après coup (le fichier de déploiement réel n'est publié par le job
`deploy` qu'une fois ce job terminé, puisque les steps d'un même job
s'exécutent toujours séquentiellement).

### Gestion des dépendances entre scripts (`scripts/ordering.py`)

Quand une PR modifie plusieurs fichiers `.sql` qui dépendent les uns des
autres, l'ordre d'exécution compte. L'ordre est **détecté automatiquement**,
uniquement entre les fichiers de la PR (un objet utilisé par un script mais
absent de la PR existe déjà dans l'environnement cible : pas d'ordre à
gérer avec lui — sauf s'il dépend d'un autre ticket pas encore livré, auquel
cas le déploiement échoue avec « object does not exist », ce qui est le bon
comportement : ça révèle un prérequis manquant au lieu de le cacher) :

1. **Objet créé par chaque fichier** : on repère la clause
   `CREATE ... IDENTIFIER(:variable)` pour les types reconnus — `TABLE`,
   `VIEW`, `TASK`, `FUNCTION`, `PROCEDURE`, `STREAM`, `STAGE` (y compris en
   `DYNAMIC TABLE`) — puis on résout la valeur littérale de cette variable
   en remontant les concaténations (`||`) du `DECLARE` jusqu'à un littéral.
   Si ce littéral contient des points (`base.schéma.objet`), seul le
   dernier segment est gardé ; un préfixe d'environnement connu
   (`DEV_`/`QUA_`/`PRD_`/`NP_`) est retiré, pour comparer les noms
   indépendamment de l'environnement et de l'ancienne convention de
   nommage. Un type non reconnu (par ex. aucun autre type Snowflake n'est
   actuellement détecté) n'est simplement pas vu comme un objet créé : il
   lui faut systématiquement une dérogation `-- depends-on` côté fichier
   qui en dépend (voir point 4).
2. **Détection des dépendances** : pour chaque paire de fichiers (A, B) de
   la PR, si le nom d'objet de A apparaît comme **mot entier** dans le texte
   de B (hors commentaires), alors A est déployé avant B. Une recherche de
   mot fonctionne aussi bien sur un `FROM` direct, un `IDENTIFIER(:var)` ou
   une jointure dans une CTE, sans avoir à comprendre le SQL en détail ; un
   faux positif (contrainte en trop) est sans gravité, contrairement à une
   dépendance manquante.
3. **Tri topologique** du graphe obtenu, en départageant les égalités par
   zone, puis par type d'objet — **un `TASK` est toujours départagé en
   dernier** parmi les fichiers prêts d'une même zone (il consomme en
   général tout le reste : tables, vues, fonctions, procédures, streams...),
   les autres types gardant l'ordre alphabétique, qui n'a pas d'autre
   vocation que la reproductibilité — puis par ordre alphabétique du
   chemin. Ce départage ne s'applique qu'entre fichiers **sans contrainte
   restante** : une dépendance explicite (détectée ou `-- depends-on`,
   point 4) reste une contrainte dure vérifiée avant ce départage, donc
   toujours prioritaire — une `-- depends-on: NOM_TASK` peut donc très bien
   forcer une task à être déployée avant un autre fichier, malgré cette
   règle par défaut. Déterministe, donc reproductible d'un environnement à
   l'autre. Une dépendance circulaire fait échouer le job avec le détail
   des fichiers en cause, **avant tout déploiement**.
4. **Dérogation manuelle**, pour les cas que la détection automatique ne
   peut pas voir (SQL dynamique, nom construit morceau par morceau) : un
   commentaire dans le script qui a besoin de la dépendance —
   ```sql
   -- depends-on: NOM_OBJET
   ```
   (plusieurs noms possibles, séparés par des virgules ; c'est une
   exception, pas une obligation systématique).

L'ordre calculé et la raison de chaque dépendance détectée sont affichés
dans le résumé du job **lint** (donc visibles **avant** toute validation
manuelle, y compris sur l'Environment `PRD`) — pas seulement dans le job
de déploiement.

### Convention de zones/dossiers par dépôt appelant (`pipeline-zones.json`)

Ce dépôt sert plusieurs dépôts SQL, qui n'organisent pas forcément leurs
fichiers de la même façon. Par défaut, la convention attendue est
`sql/<zone>/fichier.sql` avec les zones `brz`/`slv`/`gld`. Un dépôt appelant
qui utilise une autre organisation (noms de zone différents, zone en racine
plutôt que sous `sql/`, dossiers supplémentaires par type d'objet...) peut
la déclarer dans un fichier `pipeline-zones.json` à sa propre racine :

```json
{
  "BROZ": 0,
  "BROZ_RESTRICTED": 0,
  "SILV": 1,
  "Gold": 2
}
```

Chaque clé est un nom de dossier de zone (insensible à la casse), chaque
valeur son rang de déploiement (plus petit = déployé plus tôt). Deux zones
avec le **même rang** (ici `BROZ` et `BROZ_RESTRICTED`) sont déployées
indifféremment l'une avant l'autre. La zone d'un fichier est détectée en
cherchant, à n'importe quelle profondeur de son chemin, un segment qui
correspond à une des clés — donc `SILV/Dynamic_Tables/fichier.sql`
fonctionne aussi bien que `sql/slv/fichier.sql`, sans configuration
supplémentaire pour le dossier de type d'objet (`Dynamic_Tables`,
`Tables`...), qui est ignoré par le calcul.

Sans ce fichier, la convention par défaut (`brz`/`slv`/`gld` sous `sql/`)
s'applique — les dépôts déjà en place n'ont rien à changer.

## 6. Ce qui reste à décider avec l'équipe

- **Rollback** : les scripts sont `CREATE OR REPLACE` / `UPDATE`, donc pas
  de rollback automatique. À minima, consigner le lien du run GitHub
  Actions dans le ticket associé.
- **Merge automatique ou manuel** après succès du déploiement prod.
- **Conflits entre tickets concurrents** promus en parallèle vers `qual` :
  comme `qual` est une branche longue partagée, deux PR ouvertes en même
  temps vers `qual` peuvent se marcher dessus si elles touchent les mêmes
  fichiers — à gérer par l'ordre de merge, comme pour tout conflit Git
  classique.
