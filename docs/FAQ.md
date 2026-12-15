# Swedeb API Operator FAQ

Use this FAQ for common tasks on a deployed Swedeb API host and to check which corpus files it reads. See the [Operations Guide](./OPERATIONS.md) for deployment, verification, and rollback.

## How do I enter Quadlet shell?

Run rootless Podman and `systemctl --user` commands from a login session for the deployment's service account, not as root. The examples use the default staging account, `swedeb_staging`.

If the host provides `manage-quadlet`, run this from an administrator shell on that host:

```bash
cd /srv/swedeb_staging
manage-quadlet shell
```

## How do I update the Quadlet configuration?

The source files are in [`docker/quadlets/`](../docker/quadlets/). On a standalone host, work as the service user in the deployment build directory. Run `make fetch-quadlet`, review the files under `~/configuration/quadlets`, and keep any host-specific settings, especially image tags, mounts, and ports. Then run `make quadlet-install`. It copies the files to `~/.config/containers/systemd` and reloads the user manager without restarting containers.

To stage selected files from a checkout instead, use [`push-files`](../push-files). For example, to stage a reviewed N-gram worker unit:

```bash
./push-files staging \
  docker/quadlets/ngrams-worker.container configuration/quadlets/ngrams-worker.container
```

The destination is relative to `/srv/<deploy-service-user>`. The script rejects absolute paths and `..` path components. Staging a file does not install it. Use `make quadlet-install` on a standalone host or the host's `manage-quadlet install` on a deployment managed by that helper.

To apply changes to the standalone API and workers, run `make check-idle && make restart && make verify`. `make restart` does not restart Redis.

## How do I update the Swedeb image on the deployment host?

Check `Image=` in the installed API and worker units before choosing a deployment command:

- **Local image** (`localhost/swedeb-api:staging` in the checked-in units): follow the [standalone deployment procedure](./OPERATIONS.md#standalone-image-with-rootless-quadlets). It builds the image on the host. Pulling from GHCR does not update this tag.
- **GHCR image** (`ghcr.io/humlab-swedeb/swedeb-api:<tag>`): not available for now, because the GHCR workflows are disabled and publish no new images. Once they are re-enabled, use [`./manage-target staging deploy`](../manage-target) for the staging tag or `./manage-target production deploy --image-tag <version>` with the approved version. The helper pulls that tag and reinstalls the deployment. It does not change `Image=` or ship configuration files, so confirm that the installed units select the tag before deploying.

## How do I open a shell in a container?

As the service user on the deployment host, list the running containers and open a shell in the one you need. This example opens the API container:

```bash
podman ps
podman exec -it swedeb-api /bin/bash
```

## How do I check that N-grams and KWIC use separate workers?

In the checked-in deployment, `ngrams-worker.service` listens on the `ngrams` queue and `multiprocessing-worker.service` listens on the `multiprocessing` queue for KWIC. Start with the [post-deployment checks](./OPERATIONS.md#post-deployment-verification).

For a more thorough check, run [`scripts/verify_ngram_isolation.sh`](../scripts/verify_ngram_isolation.sh) as the service user on an idle staging host. It checks that KWIC can finish while an N-gram query runs and that a second N-gram ticket waits in Redis. It deliberately kills a shard process from its first N-gram ticket to test failure handling and leaves the second ticket running. Do not use it as a routine health check on a live deployment.

## What data does a running Swedeb API instance use?

The API and workers read `SWEDEB_CONFIG_PATH`, which defaults to [`config/config.yml`](../config/config.yml). Check the active config and resolve its paths **inside** the container. The checked-in Quadlets mount the corpus at `/data` read-only; the sample config's `./data/...` paths assume a local checkout. See [Data Layout](./OPERATIONS.md#data-layout) for the mounts.

The API loads these resources on first use unless `startup.preload: true` is set. The general Celery worker preloads the corpus loader's resources at startup. The dedicated KWIC worker preloads only the columns it needs from the bootstrap speech index, and the dedicated N-gram worker does not preload any corpus data.

### 1. DTM document index

The DTM document index maps matrix rows to speeches and their metadata. The metadata year-range lookup also uses it. Its location comes from `dtm.folder` and `dtm.tag` (`./data/v1.4.1/dtm/text` and `text` in the sample config). This is separate from the decoded speech index in the bootstrap corpus.

| Preference | File relative to `dtm.folder` | Contents |
|---|---|---|
| 1 | `{dtm.tag}_document_index.prepped.feather` | Selected columns with normalized types |
| 2 | `{dtm.tag}_document_index.feather` | Raw Feather index |
| 3 | `{dtm.tag}_document_index.csv.gz` | Source CSV |

[`load_speech_index()`](../api_swedeb/core/load.py) checks file modification times against the next source format. If it falls back to raw Feather, it writes the prepared Feather file. If it falls back to CSV, it writes raw Feather instead. Prepare current Feather files before mounting the data read-only so the loader does not have to write them.

### 2. Document-term matrix (DTM)

Word trends use the DTM. N-gram counts come from CWB instead. The [DTM loader](../api_swedeb/core/dtm/store.py) reads these files from `dtm.folder`:

| File | Contents |
|---|---|
| `{dtm.tag}_vector_data.npz` or `{dtm.tag}_vector_data.npy` | Term counts by speech. The loader prefers the sparse `.npz` if both exist. |
| `{dtm.tag}_token2id.json.gz` | Vocabulary mapping from token to ID |
| `{dtm.tag}_document_index.*` | Document index in the first available format listed above |
| `{dtm.tag}_overridden_term_frequency.npy` | Optional term-frequency override |

The DTM loader reads the vocabulary and index as separate files; it does not read a `_vectorizer_data.pickle` bundle.

### 3. Metadata SQLite database

`metadata.filename` points to the SQLite database (`./data/metadata/riksprot_metadata.v1.1.3.db` in the sample config). [`PersonCodecs`](../api_swedeb/core/person_codecs.py) uses the tables in `mappings.tables` to decode IDs into display labels and load the speaker manifest.

| Table                 | Key column           |
|-----------------------|----------------------|
| `chamber`             | `chamber_id`         |
| `gender`              | `gender_id`          |
| `government`          | `government_id`      |
| `office_type`         | `office_type_id`     |
| `party`               | `party_id`           |
| `sub_office_type`     | `sub_office_type_id` |
| `persons_of_interest` | `person_id`          |
| `person_party`        | `person_party_id`    |

[`SpeechRepository`](../api_swedeb/core/speech_repository.py) reads `speaker_note_id` and `speaker_note` from `speaker_notes` directly when the speech repository is initialized.

### 4. CWB corpus (KWIC and N-grams)

The Corpus Workbench (CWB) provides the token positions and annotations used by KWIC and N-gram queries. The sample config uses `cwb.registry_dir: ./data/v1.4.1/registry` and `cwb.corpus_name: RIKSPROT_CORPUS`, with a registry file named `riksprot_corpus`. Check that the registry's `HOME` path points to the binary corpus directory inside the container.

The corpus is opened on demand. Multiprocess queries create a separate `ccc-*` working directory per shard under the system temp directory.

### 5. Prebuilt speech corpus

The API reads speech metadata and text from `speech.bootstrap_corpus_folder`. There is no `speech.storage_backend` switch, and the API does not fall back to the ZIP files under `vrt.folder`.

| File relative to `speech.bootstrap_corpus_folder` | What reads it |
|---|---|
| `speech_index.feather` | The [corpus loader](../api_swedeb/api/services/corpus_loader.py) reads the decoded metadata for speech lists, KWIC enrichment, and protocol page ranges. |
| `speech_lookup.feather` | [`SpeechStore`](../api_swedeb/core/speech_store.py) reads it when initialized to map each speech ID to a file and row. |
| `{year}/{protocol_name}.feather` | `SpeechStore` loads these tables on demand for speech text and keeps up to 1024 protocol tables per store in its least-recently-used cache. |

### Which corpus files are not needed at runtime?

With the sample configuration, the API does not read `dtm/lemma/`, the top-level `speech-index.csv.gz` and `speech-index.feather` exports, or `tagged_frames/` ZIP archives. Do not confuse those top-level exports with the required `speeches/bootstrap_corpus/speech_index.feather`.

Raw metadata CSVs, source ParlaCLARIN XML in `riksdagen-records/`, `vrt/*.vrt.gz`, dehyphenation data, and intermediate speech exports are inputs or outputs of the corpus build, not runtime dependencies. Keep them if you need to rebuild the corpus.

## Which CWB s-attributes are actually used at runtime?

KWIC and N-grams use CWB structural attributes in CQP filters and fetch `speech_id` in concordance results.

### S-attributes used as filter criteria (`:: (a.<attr>=...)`)

[`query_params_to_CQP_criterias()`](../api_swedeb/mappers/cqp_opts.py) maps these `CommonQueryParams` fields:

| `CommonQueryParams` field | CQP attribute             | Registry entry              |
|---------------------------|---------------------------|-----------------------------|
| `from_year` / `to_year`   | `a.year_year`             | `year_year`                 |
| `who`                     | `a.speech_who`            | `speech_who`                |
| `party_id`                | `a.speech_party_id`       | `speech_party_id`           |
| `office_types`            | `a.speech_office_type_id` | `speech_office_type_id`     |
| `sub_office_types`        | `a.speech_sub_office_type_id` | `speech_sub_office_type_id` |
| `gender_id`               | `a.speech_gender_id`      | `speech_gender_id`          |
| `chamber_abbrev`          | `a.protocol_chamber`      | `protocol_chamber`          |

### S-attributes fetched from concordance results (`s_show=`)

Both [KWIC](../api_swedeb/core/kwic/singleprocess.py) and [N-grams](../api_swedeb/core/n_grams/compute.py) request only `speech_id` in `s_show`. KWIC uses that ID to join display metadata from the bootstrap `speech_index.feather`. N-gram computation aggregates counts and speech IDs directly from CWB without that join.

### `within` structure

API-generated KWIC and N-gram queries use `within speech`, so the `speech` parent structure is required. They do not use `within year` or `within protocol`, but filters still use `year_year` and `protocol_chamber`.

### S-attributes never referenced at runtime

The API does not query or fetch `year_title`, `protocol_title`, `protocol_date`, `speech_title`, `speech_date`, `speech_name`, or `speech_page_number`. Removing registry entries alone does not reclaim disk space. To omit the underlying data files, the corpus must be re-encoded without those attributes using `cwb-encode`.
