`fps-jupyterlab` implements the JupyterLab API.

## Extra labextension directories

Use a JSON list to load prebuilt JupyterLab extensions from additional directories,
for example when the frontend and kernel run in separate environments.

```bash
jupyverse --set 'jupyterlab.extra_labextensions_path=["/opt/shared/labextensions","/opt/team/labextensions"]'
```

Each directory should contain the extension packages. Jupyverse searches the
directories in order, then the environment's `share/jupyter/labextensions`.
The first installation of each extension wins.
