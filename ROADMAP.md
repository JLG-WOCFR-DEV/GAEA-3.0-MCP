# Feuille de route — GAEA 3.0 - MCP

Mise à jour du 22 décembre 2026 · Référence locale Gaea 3.0.0.3000 Pro sous Windows
Portage Gaea 3.0 & évolutions v2.x : **Jérôme Le Gousse** ([JLG-WOCFR-DEV/GAEA-3.0-MCP](https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP)) · Créateur original Gaea 2 : Thilothaman Viswesvaran

La priorité est de pouvoir refaire un terrain à partir d’un relevé réel, puis de retrouver la même échelle, les mêmes masques et les bons fichiers dans Blender ou Unreal. L’ordre des versions à venir est une proposition.

| Version | Objectif | État |
|---|---|---|
| 2.2.1 | Échelle physique en mètres | ✅ Livré |
| 2.3 | Imports reproductibles, manifeste, Bake, cache | ✅ Livré |
| **2.4** | **Retour visuel et mesures** | ✅ **Livré** |
| 2.5 | Fidélité au relevé, rivières, mélange des couleurs | Prochaine étape |
| 2.6 | Blender, Unreal, macros natives | Planifié |
| 3.0 | Pilotage de Gaea ouvert | Faisabilité à vérifier |

## 2.4.0 · Retour visuel et mesures ✅ Livré

L’assistant voit ce qu’il a construit et le mesure, sans ouvrir la fenêtre de Gaea et sans carte graphique.

- **Échelle réelle partout.** Ombrages et pentes utilisaient 5 000 × 2 500 m quel que soit le terrain. Ils lisent maintenant l’échelle du build (manifeste, sinon copie du terrain, sinon fiche du relevé), y compris pour une région. `images make_mask mode=slope` avait le même défaut et est corrigé. Si l’échelle est inconnue, le résultat le dit.
- **`preview render3d`** : vue en perspective aux vraies proportions, avec ombres portées. Caméra autour du terrain, ou posée dans le relief (`eye`, `target`).
- **`preview overlay`** : masques en couleurs sur le relief, avec surface couverte et recouvrements. Un masque trop faible est éclairci à l’image, jamais dans les chiffres.
- **`preview sheet`** : 3D, relief, couleur et masques dans une seule image.
- **`preview compare`** : avant, après et écart en mètres et en m³ ; planche de 3 à 8 builds pour un `sweep` ; `others=["input"]` compare le résultat au relevé d’origine.
- **`preview stats`** : percentiles, pixels bloqués à 0 et à 1, couverture à trois seuils, alertes sur les sorties constantes, vides ou trop faibles ; `output=all` passe tout le build en revue.

### Ce que ces outils ont montré sur la tuile du Verdon

Essais à 1 024 px, comparés au relevé (4 096 × 706 m).

| Graphe | Écart médian | 95 % du terrain sous | Écart maximal |
|---|---|---|---|
| Sans érosion | 0,26 m | 0,57 m | 0,71 m |
| `Erosion2`, Duration 1 | 0,74 m | 22,6 m | 105 m |
| `Erosion2`, Duration 3 | 2,7 m | 38,4 m | 196 m |
| `Erosion2`, Duration 6 | 4,7 m | 65,0 m | 310 m |

- Même au minimum, `Erosion2` comble le fond de la gorge et recule les falaises. Les valeurs sous 1 donnent les mêmes écarts que 1.
- Les dépôts d’érosion au milieu de la gorge coïncident avec l’interruption du masque d’eau.
- Le résultat de l’érosion dépend de la résolution : entre 1 024 et 4 096 px, le masque de falaises ne se recouvre qu’à 74 %. Un essai en petit ne valide pas un build final.

## 2.5 · Fidélité au relevé, rivières et mélange

1. **Garder le relevé intact.** Proposer dans `create from_dem` un graphe « fidèle » : hauteur exportée avant l’érosion, érosion réservée aux masques d’écoulement et de dépôts. *Critère : 95 % du terrain à moins de 1 m du relevé, à 1 024 et à 4 096 px.*
2. **Alerter sur la déformation.** Écrire dans le manifeste l’écart entre la sortie et l’entrée, et avertir au-delà d’un seuil choisi. *Critère : le build Duration 6 du Verdon est signalé, le build sans érosion ne l’est pas.*
3. **Séparer lit de rivière et fond de vallée.** Sélection par hauteur, pente et connexité, avec une ligne hydrographique fournie par l’utilisateur si besoin. Livrer le masque brut avec la variante affinée. *Critère : lit continu d’un bord à l’autre de la tuile, vérifié sur une référence indépendante.*
4. **Contrôler Mixer.** Comparer la base et la sortie avec une couche très contrastée, puis avec la couche 15 (`preview compare` donne maintenant l’écart de couleur). Sur Swarm 3.0.0.3000 la couleur peut rester identique, y compris sur un exemple livré avec Gaea. Conserver l’avertissement tant que ce test échoue ; évaluer une variante avec `Combine`, sans remplacer le graphe d’origine.
5. **Rendre la couverture vérifiable.** Pour chaque entrée du catalogue, distinguer modèle disponible, écriture, relecture, build et effet mesuré. Point de départ : 170 modèles pour 176 entrées, 1 369 libellés reliés sur 1 389, 917 plages numériques. Qualifier les 20 libellés restants, y compris les commandes d’interface.
6. **Défauts du relevé.** Repérer les facettes de triangulation de l’IGN et proposer un lissage limité à ces zones par un masque.

## 2.6 · Échanges et macros natives

- **Blender.** Lire le manifeste, déclarer hauteurs et masques en données non colorimétriques, conserver l’origine et les unités. Vérifier une sauvegarde et une réouverture, les quatre coins, le sens de l’axe vertical de l’image et le dénivelé. Comparer les altitudes à celles de la carte effectivement exportée.
- **Unreal.** Tester les tailles compatibles avec Landscape, le facteur vertical et la correspondance des couches. Vérifier l’import d’une tuile puis les raccords de deux tuiles dans un projet de test.
- **Macros.** Partir d’une archive native et d’un terrain de référence créés dans Gaea. Vérifier identifiant, version, dépendances et ports avant toute instanciation. Comparer le résultat à la macro exécutée dans Gaea. D’ici là, conserver les fragments portables `.graph.json` et l’inspection des archives `.macro`.
- **Nœuds restants.** Refaire les essais de `CutNoise`, `FileSequence`, `Pond` et `SpectralEmbedder` à chaque évolution du moteur. Traiter `Macro` et le marqueur `MacroName` séparément. Publier les limites observées pour chaque version.

## 3.0 · Pilotage de Gaea ouvert, sous réserve de faisabilité

Commencer par inventorier les interfaces utilisables avec la licence installée. Tester sur une scène jetable la lecture du projet actif, la sélection, la caméra, le soleil puis la capture du viewport. Une commande doit pouvoir identifier le bon document, relire son résultat et préserver les modifications non enregistrées. Si une interface fiable manque, indiquer clairement que l’action reste manuelle. Garder le fonctionnement par fichiers et Swarm indépendant de cette exploration.

## Vérification de chaque livraison

- Exécuter localement `pwsh -File scripts/verify.ps1` puis, sur Windows avec Gaea, `uv run --locked python scripts/check_g3_mcp.py`.
- Regarder `preview sheet` et comparer au build précédent avec `preview compare` avant de livrer un terrain.
- Vérifier le lancement simultané depuis plusieurs clients et la mise à jour sous Windows avec un lanceur déjà ouvert. Privilégier un test en environnement isolé avant toute bascule.
- Conserver les tests synthétiques dans le dépôt. Garder les terrains, données géographiques et exports privés sur la machine de test.
- Documenter pour chaque anomalie le graphe, la version de Gaea, la taille du build, la mesure attendue et le résultat obtenu. Un build réussi peut produire une image inutilisable.

# Versions précédentes

## 2.3.0 · Imports reproductibles, manifeste JSON, Bake et cache ✅ Livré

- **Manifeste JSON reproductible (`build_manifest.json`, `jobs manifest`)** : écrit à côté de chaque build avec empreinte SHA-256 du terrain et des sorties, échelle en mètres, `base_altitude_m`, `source_relief_m` (conservé intact même après érosion), pas de quantification 16 bits, entrées importées (avec sidecar `.meta.json`), correspondance sortie → nœud/port et liste explicite `unknown_fields`. Contrat Z3 `reconstruct_altitude_m` vérifié par CrossHair.
- **Lecture GeoTIFF complète (`core/geo.py`, `images inspect_dem`, `create from_dem`)** : distingue dimensions raster, espacement d’échantillons et largeur physique en mètres ; lit géotransformation, projection (projetée vs géographique en degrés, EPSG, unités linéaires/angulaires) et `GDAL_NODATA` ; consigne chaque coupe, remplissage NoData et interpolation. N’applique `width_m` automatiquement que si la projection est linéaire/métrique et l’emprise non ambiguë.
- **État Bake et résolution (`core/bake.py`, `inspect bake_state`, `settings set_build bake_resolution=…`, `graph unbake`)** : lit les résolutions de build/Bake/Preview/HD, les options cache et les nœuds cuits/verrouillés ; vérifié sur Swarm 3.0.0.3000 (Swarm n’écrit pas dans `Data\Cache` et échoue en code 1 sur un nœud `Baked` sans `--IgnoreCache`, donc aucune commande de cuisson headless factice n’est exposée).
- **Nettoyage sécurisé du cache par projet (`core/cache.py`, `files cache_clean`)** : prévisualise (`dry_run=true` par défaut) et distingue terrains, entrées importées, sorties et cache régénérable ; refuse répertoires partagés/inconnus, liens symboliques/jonctions sortants et caches utilisés par un build actif ; exige une confirmation utilisateur avant suppression (`dry_run=false`).

## 2.2.1 · Échelle physique disponible ✅ Livré

- `settings set_scale` écrit la largeur et le dénivelé en mètres dans une nouvelle version du terrain. Le serveur calcule le rapport entre les deux. `settings list` relit ces valeurs et `inspect validate` signale un rapport incohérent.
- `create from_heightmap` et `create from_dem` acceptent ensemble `width_m` et `relief_m`. Dans `create from_spec`, les deux champs vont dans `spec`. Les préréglages sauvegardés conservent les dimensions. Une macro réinsérée hérite du terrain de destination.
- Essai local sur une même tuile LiDAR à 1 024 px. En ne changeant que l’échelle de 5 000 × 2 500 m à 4 096 × 705,86 m, la part du masque de falaises supérieure à 0,5 est passée de 42,592 % à 5,792 %. Chaque build a écrit les six fichiers attendus. Ce contrôle mesure la sensibilité de la pente à l’échelle. Il ne valide pas la classification géologique.
- Le serveur ne déduit pas l’altitude de base du dénivelé. Elle reste à conserver à part.
