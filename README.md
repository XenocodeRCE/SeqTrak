# midi2seqtrak

Convertit un fichier MIDI Standard (`.mid`) en projet pour le **Yamaha SEQTRAK**,
directement via USB-MIDI (SysEx). L'outil écrit dans un des 8 slots de projet de
la machine, puis relit et compare ce qui a été écrit.

Protocole basé sur [jaeggerr/seqtrak-docs](https://github.com/jaeggerr/seqtrak-docs)
(clon local dans `reference/seqtrak-docs`, vérifié sur matériel).

## Prérequis

```powershell
pip install mido python-rtmidi
```

SEQTRAK branché en USB, séquenceur arrêté, dernier firmware.

## Utilisation

```powershell
# 1) Aperçu (aucune écriture)
python midi2seqtrak.py data\midi\daft_punk-veridis_quo.mid

# 2) Écrire dans le projet 1 (attention : écrase ce projet)
python midi2seqtrak.py data\midi\daft_punk-veridis_quo.mid --project 1 --write

# Lire l'état de la machine / lister les ports MIDI
python midi2seqtrak.py --info
python midi2seqtrak.py --list
```

Options : `--bars-per-pattern 1..8` (défaut 8 = 128 pas), `--no-dedup`,
`--min-notes N` (défaut 2), `--fit-sounds`, `--no-verify`, `--port SEQTRAK`,
`--map SPEC`.

## Pipeline complet (une commande, sans analyse manuelle)

```powershell
python midi2seqtrak.py data\midi\mon_morceau.mid --project 4 --write
```

Étapes exécutées automatiquement :

1. **Lecture du MIDI** — notes `(piste, canal, tick, durée, hauteur, vélocité)`,
   tempo, longueur en mesures (1 mesure 4/4 = 1920 ticks).
2. **Sources** — pistes mélodiques par piste MIDI ; canal 10 éclaté par hauteur
   de drum. Curatage automatique :
   - hauteurs de drums qui ont **exactement les mêmes frappes** → fusionnées en
     une seule piste (ex. couche clap `d28+d39`) ;
   - sources avec moins de `--min-notes` notes → ignorées.
3. **Affectation des pistes** :
   - mélodiques → SYNTH 1 / SYNTH 2 / DX / SAMPLER ; en `--write` (ou
     `--fit-sounds`) l'outil lit les **noms des sons du projet cible**
     (`01 1p 35`) et place chaque source selon son rôle détecté
     (`bass` → son « BASS », `pad` → son « PAD/STRING », `melody` → « LEAD ») ;
   - drums → indices GM (35/36 kick, 38/40 snare, 39 clap, 42/44 hat 1, 46
     hat 2, toms → PERC 1, percussions → PERC 2), puis piste libre la plus
     proche de l'indice attendu.
4. **Plan** — découpage en blocs de 8 mesures, déduplication des blocs
   identiques (≤ 6 patterns/piste), chaînage en scènes (≤ 16).
5. **Écriture SysEx** — sélection du projet, `Pattern Select Mode = 1`, purge
   des scènes/patterns, notes (piano roll `72` ou step record `70`), longueurs,
   tempo/master/swing, scènes `71`, sauvegarde `01 32 00 01`.
6. **Vérification** — relecture complète (piano roll / step record / scènes) et
   comparaison avec ce qui a été écrit.

### Réduction automatique si le MIDI dépasse les capacités

- **Trop de sources mélodiques** (> 4, ou > nombre de pistes ayant un son
  dans le projet cible) : fusion gloutonne des sources **les plus proches en
  hauteur** tant que le total de patterns du groupe reste ≤ 6 (limite du
  piano roll). Ex. Aerodynamic : 7 sources → 3 groupes (`t1+t5+t3`,
  `t2+t9+t8`, `t4`) pour le projet 2 (3 sons utilisables).
- **Plus de 7 hauteurs de drums** : fusion des paires qui partagent le même
  indice GM (ex. 35+36 kick, 38+40 snare), sinon les hauteurs les plus proches.
- Si aucune fusion ne respecte la limite de 6 patterns, l'outil s'arrête avec
  un message explicite (utiliser `--map`).

### Comparaison auto / manuel (Da Funk, projet 4)

| Version | Pistes | Événements écrits | Scènes |
|---|---|---|---|
| auto brut (avant curatage) | 11 (SAMPLER 1 note, HAT 2 = doublon du clap) | 533 | 9 |
| auto curaté (défaut actuel) | 9 | 494 | 9 |
| auto curaté + `--fit-sounds` | 9 (identique au manuel) | 494 | 9 |
| manuel `--map` (écrit sur la machine) | 9 | 494 | 9 |

Le plan automatique (curaté, avec fit) est **identique au plan manuel** : même
affectation des pistes, mêmes patterns, mêmes scènes (vérifié
programmatiquement, contenu identique).

### Mapping explicite (`--map`)

Surcharge manuelle du mapping automatique (prioritaire sur `--fit-sounds`).

Quand un MIDI a trop de pistes (ex. 7 mélodiques, max 4), `--map` permet de
fusionner plusieurs sources sur une même piste :

```
--map "dest=src+src,dest=src,..."
dest  : kick snare clap hat1 hat2 perc1 perc2 synth1 synth2 dx sampler
src   : t<N> = piste MIDI N (mélodique)   d<P> = hauteur de drum P
```

Exemple (Aerodynamic, 7 pistes mélodiques + 8 hauteurs de drums → 9 pistes) :

```powershell
python midi2seqtrak.py data\midi\daft_punk-aerodynamic.mid --project 2 --write `
  --map "synth1=t8+t9,synth2=t1+t3+t5,dx=t4+t2,kick=d35+d36,snare=d38+d40,clap=d39,hat1=d44,hat2=d55,perc1=d41"
```

Limite découverte sur matériel : le piano roll accepte **une seule note par
(temps, hauteur)** — un second ajout au même instant et à la même hauteur est
ignoré. Le convertisseur déduplique donc ces collisions (il garde la vélocité la
plus forte / la durée la plus longue) avant d'écrire.

### Depuis une analyse Hooktheory (TheoryTab)

Quand il n'y a pas de MIDI fiable en ligne, `hooktheory_to_midi.py` fabrique un
MIDI depuis les données Hookpad d'une page TheoryTab
(`https://www.hooktheory.com/v1/songs/public/<hash>?fields=ID,xmlData,song,jsonData`) :

- mélodie en degrés de gamme (`sd`, `octave`, `beat`, `duration`)
- accords en chiffres romains (`rel`), y compris renversements et accords
  secondaires (ex. `V43/V`, `ii43`, `viio/VII`)
- basse = note basse de chaque accord (selon renversement), un octave plus bas

Exemple (Justice – Let There Be Light, Verse + Outro) :

```powershell
python hooktheory_to_midi.py `
  --verse data\hooktheory\verse.json --verse-rel "i viio/i viio/VII V/i i viio/i viio/VII V/i i viio/i viio/VII V/i" `
  --outro data\hooktheory\outro.json --outro-rel "I6 viio/V V43/V IV V42/V V7/iii ii43 V7" `
  -o data\midi\justice_let_there_be_light.mid

python midi2seqtrak.py data\midi\justice_let_there_be_light.mid --project 3 --write `
  --map "synth1=t3,synth2=t2,dx=t1"
```

Pistes générées : t1 = mélodie, t2 = accords, t3 = basse. Le TheoryTab n'a pas
de batterie ; elle n'est donc pas générée.

## Mapping MIDI → SEQTRAK

| Source MIDI | Piste SEQTRAK | Format d'écriture |
|---|---|---|
| Piste(s) mélodique(s), dans l'ordre | SYNTH 1, SYNTH 2, DX, SAMPLER (parties 7-10) | piano roll synthé `72 (local<<4) 00 …` |
| Canal 10 (index 9), éclaté par hauteur | notes GM 36→KICK, 38→SNARE, 39→CLAP, 42/44→HAT 1, 46→HAT 2, puis pistes libres (parties 0-6) | step record `70 tt 00 ss nn vv gh gl` |
| Plusieurs canaux d'une même piste MIDI | regroupés sur une seule piste SEQTRAK | idem |

- 1 pas = 16e = 120 ticks ; 1 mesure 4/4 = 1920 ticks (on suppose 4/4).
- `eventTime = pas*120 + 60` (micro-timing neutre), `gate` = durée de la note.
- Limites matérielles : 11 pistes, **6 patterns/piste**, **128 pas/pattern**,
  **16 scènes**. Le morceau est découpé en blocs de 8 mesures ; les blocs
  identiques d'une même piste sont dédupliqués en un seul pattern et chaînés
  par des **scènes** (song mode).
- Les sons (presets) de chaque piste ne sont pas modifiés : ils restent ceux du
  projet cible. Volume des pistes utilisées réglé à 100, mute désactivé.
- Tempo, master step et swing neutre sont écrits depuis le MIDI.

## Sur la machine

- Le convertisseur passe le projet cible en slot courant (`01 10 15` vérifié).
- Pour écouter la structure complète : entrer en **Song mode** avec
  `[ALL]` + `[PROJECT↑]`, choisir une scène avec une Drum key, puis `[⏻/PLAY]`.
- En mode pattern simple, les pistes jouent leur *pattern sélectionné* (le
  dernier écrit), pas la scène.
- La sauvegarde est envoyée (`01 32 00 01`, *Project Save*). Une extinction
  normale (appui long sur `[⏻/PLAY]`) sauvegarde aussi.

## Notes

- Un projet « image binaire » n'est pas injectable : l'encodage interne du
  projet n'est pas décodé. La voie fiable est l'écriture piste par piste
  (step record + piano rolls) décrite dans la doc.
- Les commandes de re-typage d'une piste drum en SYNTH existent
  (`01 33 00 <part> 02`) mais sont **destructives** (efface le pattern) et ne
  sont pas utilisées automatiquement.
