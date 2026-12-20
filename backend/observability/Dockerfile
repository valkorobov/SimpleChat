FROM grafana/grafana:13.3.3
# Keep the signed app in the image so offline restarts need no plugin catalog.
USER root
ENV GF_PATHS_PLUGINS=/opt/grafana-plugins
RUN grafana cli --pluginsDir "$GF_PATHS_PLUGINS" plugins install grafana-exploretraces-app 3.2.1
USER 472
