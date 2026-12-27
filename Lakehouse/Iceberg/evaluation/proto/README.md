# AlpaSim's messages for policies and renderers

Copied without changes from [NVlabs/alpasim](https://github.com/NVlabs/alpasim),
`src/grpc/alpasim_grpc/v0/`, at commit `8f5b8941db56cf3aaaa6bfdb5f5a565ed35fc90d` (version 0.224.0,
15 December 2026). Copyright NVIDIA Corporation, Apache License 2.0 (`LICENSE`).

A policy server here answers `EgodriverService` (`egodriver.proto`); the other files hold what that one
imports. `../protocol.py` makes the Python modules from them with `grpc_tools`, for whatever Python and
protobuf version it runs on, unless AlpaSim's own `alpasim_grpc` package is installed. They are kept in
`.generated/`, which is not part of the repository.

To move to another AlpaSim version, copy the four files again, change the commit above and in
`../alpasim_scene.py`, and run the tests of the policy server and the closed loop.
