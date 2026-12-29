# Policies and datasets

One sheet per driving policy (`policies/`) and per dataset (`datasets/`), and one for the cameras of each
vehicle that they mean (`cameras/`). A policy's sheet says what it has to be given and what it returns, a
dataset's what its adapter supplies. `../registry.py` sets one against the other:

```bash
python registry.py check --dataset synthetic --policy vavam
```

- **runs**: the policy gets what it was made for.
- **runs adapted**: it runs, but gets something else than in its training. What that is stands next to
  it. Two versions of one policy are still compared fairly that way, two different policies less so.
- **cannot run**: with the reason, and with what would change it.

`run_suite.py`, `gate.py` and `compare_suites.py` take only policies and datasets with a sheet. `run_eval.py`
also takes a class without one, to try something out.

**A new policy**: copy [policy-form.yaml](policy-form.yaml), which explains every field. It is also what to
send to somebody who wants a policy evaluated. **A new dataset**: write the adapter
(`../scenario.py`, `DatasetAdapter`) and copy [dataset-form.yaml](dataset-form.yaml). Then write the table below
anew with `python registry.py table`; a test compares it with the sheets.

**Cameras.** Under `camera_set`, the sheet of a policy names the cameras that it was trained with, and that of a dataset those that
it has. If they differ, the policy gets [converted images](../README.md#converted-images) in open loop, provided that at least half of
each view is covered. A set describes one vehicle that stands for many. For a policy, copy [camera-form.yaml](camera-form.yaml). For a
dataset, `python registry.py cameras --dataset ...` writes it from the calibration. Look at the licence before you commit it:
that of NVIDIA's dataset forbids passing any part of it on, metadata included (section 4.6 on its
[page](https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles)). So `cameras/nvidia.yaml` is made from what NVIDIA has
published elsewhere under Apache-2.0.

**Training.** `trained_on` describes in words the datasets a policy was trained on. `manifests` names the
[training manifests](../README.md#training-manifests) containing the clips themselves, including those of the policy it was made from. Gates
and comparisons reject any suite that shares a drive with these manifests. When the exact clips are unknown here, `seen` states what is
known instead, and every result repeats that note.

**What a sheet says is tested.** Nothing is scored before dataset and policy have passed the
[input check](../README.md#input-check): the adapter has to supply what its sheet promises, and the plans of the policy have to
depend on everything that its sheet names and on nothing else. What fails there and is right all the same goes under
`waived`, by the name of the question and with the reason, which every result then repeats.

Licences and training data are copied from the sources that each sheet names, as of 27 December 2026 (for NVIDIA's
split of its dataset, 29 December). They are no legal advice.

## What runs where

Of several reasons the table names one. `registry.py check` lists them all.

<!-- table: written by registry.py -->

### NVIDIA Physical AI Autonomous Vehicles

| policy | open loop | closed loop on tracks | closed loop with images |
|---|---|---|---|
| `constant_turn_rate` | runs | runs | cannot run: nothing here can draw this dataset's scenes yet |
| `constant_velocity` | runs | runs | cannot run: nothing here can draw this dataset's scenes yet |
| `image_follower` | cannot run: it knows drawings, not photographs | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |
| `image_follower_nuplan` | cannot run: it knows drawings, not photographs | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |
| `reactive_idm` | runs | runs | cannot run: nothing here can draw this dataset's scenes yet |
| `replay_human` | runs | runs | cannot run: nothing here can draw this dataset's scenes yet |
| `route_idm` | cannot run: the dataset has no route | runs | cannot run: nothing here can draw this dataset's scenes yet |
| `stationary` | runs | runs | cannot run: nothing here can draw this dataset's scenes yet |
| `alpamayo2_super` | runs | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |
| `alpamayo_1_5` | runs | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |
| `alpamayo_r1` | runs | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |
| `diffusiondrive` | runs adapted: cam_l0 is made from camera_cross_left_120fov and camera_front_wide_120fov (covers 100% of it, 0.6 times as sharp); cam_f0 is made from camera_front_wide_120fov (covers 100% of it, 0.6 times as sharp); cam_r0 is made from camera_cross_right_120fov and camera_front_wide_120fov (covers 100% of it, 0.6 times as sharp); is always told to go straight on | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |
| `ltf` | cannot run: there is no bridge to it yet | cannot run: there is no bridge to it yet | cannot run: there is no bridge to it yet |
| `vavam` | runs adapted: cam_f0 is made from camera_front_wide_120fov (covers 100% of it, 0.6 times as sharp); is always told to go straight on | cannot run: it drives by images | cannot run: nothing here can draw this dataset's scenes yet |

### Computed drives in five situations, 60 clips (synthetic.py)

| policy | open loop | closed loop on tracks | closed loop with images |
|---|---|---|---|
| `constant_turn_rate` | runs | runs | runs |
| `constant_velocity` | runs | runs | runs |
| `image_follower` | runs | cannot run: it drives by images | runs |
| `image_follower_nuplan` | runs adapted: cam_f0 is made from camera_front (covers 100% of it, 0.2 times as sharp) | cannot run: it drives by images | runs |
| `reactive_idm` | runs | runs | runs |
| `replay_human` | runs | runs | runs |
| `route_idm` | runs | runs | runs |
| `stationary` | runs | runs | runs |
| `alpamayo2_super` | cannot run: it knows photographs, not drawings | cannot run: it drives by images | cannot run: it knows photographs, not drawings |
| `alpamayo_1_5` | cannot run: it knows photographs, not drawings | cannot run: it drives by images | cannot run: it knows photographs, not drawings |
| `alpamayo_r1` | cannot run: it knows photographs, not drawings | cannot run: it drives by images | cannot run: it knows photographs, not drawings |
| `diffusiondrive` | cannot run: it knows photographs, not drawings | cannot run: it drives by images | cannot run: it knows photographs, not drawings |
| `ltf` | cannot run: there is no bridge to it yet | cannot run: there is no bridge to it yet | cannot run: there is no bridge to it yet |
| `vavam` | cannot run: it knows photographs, not drawings | cannot run: it drives by images | cannot run: it knows photographs, not drawings |

<!-- end of the table -->
