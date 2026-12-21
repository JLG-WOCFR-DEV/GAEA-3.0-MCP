# Feuille de route — GAEA 3.0 - MCP

Mise à jour du 21 décembre 2026 · Référence locale Gaea 3.0.0.3000 Pro sous Windows
Portage Gaea 3.0 & évolutions v2.x : **Jérôme Le Gousse** ([JLG-WOCFR-DEV/GAEA-3.0-MCP](https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP)) · Créateur original Gaea 2 : Thilothaman Viswesvaran

La priorité est de pouvoir refaire un terrain à partir d’un relevé réel, puis de retrouver la même échelle, les mêmes masques et les bons fichiers dans Blender ou Unreal. Les versions après la 2.3.0 indiquent un ordre de travail proposé.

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

## 2.4 · Qualité des masques et du mélange

1. **Mesurer chaque sortie.** Ajouter à `preview stats` les percentiles, les pixels saturés, la couverture par seuil et une alerte sur les masques constants. Tester les masques de pente, de dépôts et d’écoulement en 1 024 puis 4 096 px.
2. **Séparer lit de rivière et fond de vallée.** Proposer une sélection par hauteur, pente et connexité. Permettre une ligne hydrographique fournie par l’utilisateur. Livrer le masque brut avec la variante affinée. Vérifier les interruptions du lit et les débordements sur les berges à partir d’une référence indépendante.
3. **Contrôler Mixer.** Comparer les pixels de la base et de la sortie avec une couche colorée volontairement contrastée, puis avec la couche 15. Sur Swarm 3.0.0.3000 la couleur peut rester identique, y compris sur un exemple livré avec Gaea. Conserver l’avertissement tant que ce test échoue. Évaluer une variante explicite avec `Combine` et un masque, sans remplacer le graphe original.
4. **Rendre la couverture vérifiable.** Pour chaque entrée du catalogue, distinguer modèle disponible, écriture réussie, relecture, build et effet mesuré. Le point de départ est de 170 modèles pour 176 entrées, 1 369 libellés reliés à une ou plusieurs clés sur 1 389 pour les modèles disponibles, et 917 plages numériques. Qualifier les 20 libellés restants, y compris les commandes d’interface.

## 2.5 · Échanges et macros natives

- **Blender.** Lire le manifeste, déclarer hauteurs et masques en données non colorimétriques, conserver l’origine et les unités. Vérifier une sauvegarde et une réouverture, les quatre coins, le sens de l’axe vertical de l’image et le dénivelé. Comparer les altitudes à celles de la carte effectivement exportée.
- **Unreal.** Tester les tailles compatibles avec Landscape, le facteur vertical et la correspondance des couches. Vérifier l’import d’une tuile puis les raccords de deux tuiles dans un projet de test.
- **Macros.** Partir d’une archive native et d’un terrain de référence créés dans Gaea. Vérifier identifiant, version, dépendances et ports avant toute instanciation. Comparer le résultat à la macro exécutée dans Gaea. D’ici là, conserver les fragments portables `.graph.json` et l’inspection des archives `.macro`.
- **Nœuds restants.** Refaire les essais de `CutNoise`, `FileSequence`, `Pond` et `SpectralEmbedder` à chaque évolution du moteur. Traiter `Macro` et le marqueur `MacroName` séparément. Publier les limites observées pour chaque version.

## 3.0 · Pilotage de Gaea ouvert, sous réserve de faisabilité

Commencer par inventorier les interfaces utilisables avec la licence installée. Tester sur une scène jetable la lecture du projet actif, la sélection, la caméra, le soleil puis la capture du viewport. Une commande doit pouvoir identifier le bon document, relire son résultat et préserver les modifications non enregistrées. Si une interface fiable manque, indiquer clairement que l’action reste manuelle. Garder le fonctionnement par fichiers et Swarm indépendant de cette exploration.

## Vérification de chaque livraison

- Exécuter localement `pwsh -File scripts/verify.ps1` puis, sur Windows avec Gaea, `uv run --locked python scripts/check_g3_mcp.py`.
- Vérifier le lancement simultané depuis plusieurs clients et la mise à jour sous Windows avec un lanceur déjà ouvert. Privilégier un test en environnement isolé avant toute bascule.
- Conserver les tests synthétiques dans le dépôt. Garder les terrains, données géographiques et exports privés sur la machine de test.
- Documenter pour chaque anomalie le graphe, la version de Gaea, la taille du build, la mesure attendue et le résultat obtenu. Un build réussi peut produire une image inutilisable.
