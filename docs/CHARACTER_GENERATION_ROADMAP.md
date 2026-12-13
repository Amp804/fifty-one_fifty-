# Reusable characters, generation controls and game meshes

**Next creative phase of Fifty One Fifty** • Discussion of December 13, 2026,
00:14–01:01 Eastern • “Embedding-Conditioned Generation”

This is a reconstruction from the four recovered user turns and available
assistant context. It is not a verbatim transcript. The product goals came
from the owner. Techniques and tools below are options. No training run,
schema, hardware benchmark, third-party integration or production job is
approved by this record. See the [desktop plan](DESKTOP_PRODUCT_PLAN.md)
for current gallery work.

## The four questions in order

| Eastern time | Owner's question, lightly edited | Direction to preserve |
| --- | --- | --- |
| 00:14 | Can I put my library's DINO and other embeddings and scores into training to push generation in a direction? | Reuse compatible features for ranking now. Test a trainable conditioning adapter for direct control later. |
| 00:46 | Is an embedding-conditioned partial fine-tune a model like a partial fine-tune and an RAE generator combined? | Partial tuning describes which weights change. A representation autoencoder changes what the generator works on. They are independent decisions. |
| 00:55 | Can I recreate a character easily and change the viewing angle like the Nano Banana example? | Save a persistent fictional character, separate identity from camera and pose, then compare generated views with actual 3D control. The example describes a desired experience. Its internal mechanism is unknown. |
| 01:01 | Can the same work make a mesh for a video game character? | Aim for an editable textured mesh with a skeleton. Use the same character to drive image generation, animation, engine export and labeled renders. |

**Success looks like this.** Pick a saved character, change the camera from
front to three-quarter view, change clothes or pose and keep the same face
and build. Reopen the character later with the same approved references and
versions. Export a game asset that passes animation checks. Trace every
output back to its character revision and recipe.

## 1. Reuse the measurements already paid for

Keep three operations separate.

- **Search and rank.** Compare eligible stored vectors, interpolate compatible
  references and rank existing images or newly generated candidates. Reranking
  changes what is selected. It cannot change a generator's weights or sampling.
- **Learn a score.** Use representative, reviewed positive and negative
  examples or graded labels. Start with a few hundred varied crops for one
  clearly defined trait if available. Test a small linear classifier or
  regressor on frozen features before a larger model. Treat sample size as a
  pilot choice. Learn directions from examples. Individual DINO coordinates
  have no built-in labels such as nose width.
- **Condition generation.** Train a component that maps compatible features
  and scores to a signal the generator can use while producing an image.
  Sliders have meaning only after testing how the output responds.

Use identity features for consistency checks, DINO for visual structure and
regional similarity, SigLIP for semantic alignment, and landmarks, segmentation
or pose for measurable geometry. Keep subjective preference and photorealism
separate from anatomy. Track camera, pose, expression, crop, lighting, clothing,
occlusion and perspective. A hidden region is unknown. Never fill it with zero.

For an exploratory direction, subtract the mean of matched negative examples
from the mean of matched positives in one compatible feature space. Compare
rankings on held-out subjects. Test if clothes, background or angle explain the
result. A useful search direction may still fail as a generation control.

### Example discussed overnight

Illustrative training record only. The two vector prefixes below are truncated
and cannot be used as inputs. Numbers illustrate continuous controls and carry
no calibrated meaning. No production file or person's measurements are claimed.

```yaml
image: 492186.jpg
caption: "Photographic portrait..."
dino_embedding: [0.021, -0.142]    # prefix only
siglip_embedding: [0.083, 0.219]  # prefix only
attribute_scores:
  face_elongation: 0.72
  cheekbone_definition: 0.81
  muscularity: 0.45
  thigh_thickness: 0.78
  skin_texture: 0.86
  photorealism: 0.94
```

For a real experiment, reference the source file ID, asset UUID, content
version and region, plus the feature model, revision, preprocessing, dimensions,
normalization, pooling, confidence and provenance. Point to the existing
artifact when possible. Check whether a feature is whole-image, face or body
region, pooled or spatial, current or stale. Resolve current locations at use
time. Never concatenate incompatible vectors and assume the result will work.

## 2. How the training options fit together

| Route | Change | Decision |
| --- | --- | --- |
| Existing generator plus ranking | Score candidate outputs against targets | Cheapest baseline. Measure how many samples it takes to get a match. |
| Concept Sliders | Learn small changes for a particular visual concept | Test a single control and measure unintended changes. |
| FLUX.1 / SRPO with an image and score adapter | Keep the generator frozen initially. Train projections for image references and masked numeric controls alongside text. | Preferred first custom training experiment. An IP-Adapter-style design is a reference, not guaranteed checkpoint compatibility. |
| Embedding-conditioned partial fine-tune | Train the new conditioning modules and, only if justified, selected existing layers | Compare against the frozen baseline. Recheck existing LoRAs, prompt adherence, identity and image quality. |
| Representation autoencoder (RAE) | Use a representation encoder, trained decoder and compatible generator operating in the new latent space | Longer-term research. A stock FLUX VAE swap cannot establish compatibility. A pooled search vector generally lacks the spatial tokens a decoder needs. |

Keep text encoders, visual feature encoders, the autoencoder and the generator
distinct. For the adapter path keep the original text and latent paths intact
initially. Project DINO and SigLIP features separately, encode each score with
its availability mask, and learn how to inject the signals. Keep controls
optional so text-only and missing-condition cases can be tested. Use
different reference and target views where possible to discourage copying.

Other leads discussed included Stable unCLIP, SDXL Refiner, FLUX-compatible
IP-Adapter variants, PuLID-FLUX for identity, REPA-G, RAE and RAEv2. Treat
refinement, reference conditioning, representation alignment and latent-space
replacement as different experiments. Verify exact builds and input shapes
before trying them. No need to adopt all of them.

### Experiment design added for the next session

Hold prompt, seed set, sampler, checkpoint and unrelated conditions constant.
Sweep one requested attribute at low, middle and high values. Compare text
alone, reranking, a slider and the adapter. Review contact sheets and report
whether the target changed in order, what else drifted, identity retention,
prompt adherence, realism, runtime and peak VRAM. Use independent measurements
or blind review as a check against optimizing a score's own mistakes.
Split by identity and duplicate family before training. Keep synthetic children
of one source together. Stop expanding if the simpler baseline performs as well.

## 3. A persistent character with independent controls

First aim for reuse from reference images without per-character training.
Add a character LoRA only if the measured consistency gain warrants it. A
seed alone cannot store identity across different compositions and models.

| Keep with the fictional character revision | Keep with each shot or output |
| --- | --- |
| Stable character UUID and revision, approved reference set, view and subject labels | Character revision, chosen reference IDs, scene, wardrobe and expression |
| Face and body geometry, identity features, DINO and SigLIP references, trait ranges and confidence | Camera yaw, pitch, roll, distance, focal length, framing and pose |
| Optional identity adapter, face/body LoRAs, geometry, materials, mesh, rig and splat versions | Prompt, checkpoint, encoder, VAE, workflow versions, weights, seed and output references |
| Evidence history, corrections, usage permissions and rejected references | Real, generated or rendered origin, parent asset, review status, scores and measured drift |

People describes observed library subjects. A fictional character has its own
identity and revision history. A file UUID identifies a file record. Keep
these namespaces independent. Never convert a People profile into a character
automatically. A new view is a candidate until reviewed. Keep early approved
references available so repeated generation cannot silently replace identity.

### Three ways to change the angle

1. **Generate another view.** Try a Qwen Image Edit Multiple Angles LoRA or a
   compatible reference-conditioned workflow. Compare front, three-quarter,
   side and rear views. Check facial structure, proportions and asymmetric
   details. A plausible image may invent the unseen side.
2. **Inspect a Gaussian splat.** H3 Image-to-Splat in ComfyUI is a candidate
   for an orbit preview. Verify coverage and artifacts from unseen views.
   A splat does not supply animation-ready topology, joints or skin weights.
3. **Control a mesh.** Use editable geometry for repeatable camera transforms,
   measurements and poses. Investigate SMPL-X for body pose and shape, and
   parametric character tools for explicit edits. Render pose, depth, masks
   or normals to guide a compatible FLUX/SRPO workflow. Track the difference
   between rotating a camera, turning a head and changing a body pose.

## 4. From character to game asset

Choose based on the destination. Compare a parametric human base such as
MakeHuman/MPFB or MetaHuman for an Unreal workflow with reconstruction
candidates TRELLIS.2, Hunyuan3D-2/2.1, InstantMesh and Rodin. Check local
versus hosted operation and redistribution terms before sending assets or
choosing a dependency. These are candidates, not installed integrations.

1. Assemble reviewed references and proportions. Establish consistent scale,
   neutral pose and camera convention. Keep uncertain back and side details visible.
2. Generate or edit the mesh. Inspect silhouette and anatomy from several views.
   Retopologize for deformation, unwrap UVs and prepare textures and PBR materials.
3. Rig the skeleton and adjust skin weights. Explore Blender Python, UniRig
   or AccuRIG. Add facial blendshapes where needed. Check face, fingers,
   shoulders, elbows, hips and knees during motion.
4. Prepare levels of detail and collision geometry. Test scale, bone hierarchy,
   materials, animations and export/import in Blender and one target engine
   first. Unreal, Unity and Godot are options. A successful file export
   alone is insufficient.
5. Render the same rig across cameras, poses, lighting and expressions.
   Hundreds of labeled views are possible later. Start small. Store camera
   transforms, proportions, facial geometry, depth, pose, character revision,
   embedding references and scores. Mark renders as synthetic and separate
   training, evaluation and original references. Compare against real
   imagery to detect render bias before adding more synthetic examples.

**Correction to an earlier suggestion.** The H3 Image-to-Splat model card
describes a ComfyUI splat workflow. The broader ideas discussed around H3
included DINOv3 conditioning, Windows automation, REST/MCP, optimization,
textures, UniRig and animation. Verify those separately for the exact project.
Do not assume the splat workflow ships a complete rigging system.

## 5. Workstation and integration boundaries

Plan for Windows, RTX 3090 24 GB, RTX 4060 Ti 16 GB and 64 GB system RAM.
Treat the GPUs as separate memory budgets. Schedule independent jobs or
sequential stages only where supported. Estimate scoring, interpolation and
ranking first. A one-trait slider or optimized adapter is a candidate for a
measured pilot. A partial fine-tune is more demanding. Defer a large RAE
training run from scratch. These are feasibility judgments, not benchmarks.

- TRELLIS.2 lists a 24 GB minimum and Linux testing. The 3090 meets the
  nominal memory floor. Windows ports, peak usage and compatibility remain
  untested here.
- The 10 GB shape, 21 GB texture and 29 GB combined figures apply to
  Hunyuan3D **2.1**. Test shape first and unload it before a separate texture
  run if supported. Verify actual headroom and dependencies before scaling.
- Fifty One Fifty owns references, approved profiles, search, experiment
  manifests, review and provenance. ComfyUI or Forge can execute compatible
  generation workflows. Dedicated training tools handle weight updates.
  Blender and engine tools own mesh cleanup, rigging and export. Keep model
  downloads and heavy jobs out of ordinary gallery search.

## 6. What can start before the gallery is finished

**Now, independently.** Build the [synthetic profile exercise](CODEX_NEXT_STEPS.md#character-preparation)
with one invented character, two views and one missing feature. It needs
no real files, model downloads, GPU, database or gallery changes. Design the
feature inventory and evaluation sheet. Defer live inventory until authorized.

**After the gallery and People foundation.** Verify available embeddings
and region coverage. Pilot one trait and ranking baseline, then identity
conditioning and multi-angle generation. Compare view consistency with a
parametric base or image-to-mesh pilot. Add editing, rigging, animation,
viewport, one game export and a labeled render loop. Use the reviewed examples
to test an adapter before any selective backbone training. Keep the RAE path
independent. A small adapter feasibility test need not wait for game export.

**Open decisions.** Which trait is measurable enough to start with? Which
stored features have verified compatible references? What identity drift is
acceptable across viewpoints? Which engine and export target matter first?
Does a zero-shot reference workflow meet the goal without a custom LoRA?
Record evidence and revise the plan after each pilot.

### Technical starting points

- [IP-Adapter](https://github.com/tencent-ailab/IP-Adapter), [Concept Sliders](https://github.com/rohitgandikota/sliders) and [the RAE paper](https://arxiv.org/abs/2510.11690)
- [H3 Image-to-Splat](https://huggingface.co/tazmannner/H3-Image-to-Splat), [TRELLIS.2](https://github.com/microsoft/TRELLIS.2) and [Hunyuan3D 2.1](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1)
- [Current input contract](CURRENT_LOCATION_MODEL_INPUT.md), [identity semantics](IDENTITY_SEMANTICS.md) and [project state](../PROJECT_STATE.md)
