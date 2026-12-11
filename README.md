# CSC 581 Project – Core Implementation

This project introduces a Kubernetes object-detection pipeline running on an RKE2 cluster (FABRIC testbed, provisioned with `rke2(cluster).ipynb`).
 **Persistence is implemented**: storage uses a PersistentVolumeClaim (storage-pvc, 5Gi) backed by a PersistentVolume (storage-pv, hostPath /mnt/csc581-storage) on node2.

## Architecture


<img src="architecture/CSC-581-Diagram-Report (No Fig. Label ) Final Version.jpg" width="850">

### Data Flow Diagram

<img src="architecture/CSC-581-Diagram-Report-2 Final Version.jpg" width="850">

| Component | Kind | Replicas | Service | Port |
|---|---|---:|---|---:|
| upload-api | Deployment | 1 | `upload-api-svc` (NodePort 30080) | 8080 |
| preprocessor | Deployment | 1 | `preprocessor-svc` (ClusterIP) | 8081 |
| inference + access-logger sidecar | Deployment | 3 | `inference-svc` (ClusterIP) | 8082 |
| model-cache| DaemonSet | 1 per node | --- | ---
| storage (PVC storage-pvc) | Deployment | 1 | `storage-svc` (ClusterIP) | 8083 |

Services find each other through Kubernetes DNS (for example `http://inference-svc:8082`). All inter-service calls use timeouts and retries.

## Files

```
Main Component Files:
app/          Python source for the 4 services (+ common.py as a helper)
configmaps/   pipeline-code-configmap.yaml 
persistance_storage/ storage-pv.yaml, storage-pvc.yaml
deployments/  upload-api-deployment.yaml, preprocessor-deployment.yaml, inference-deployment.yaml, storage-deployment.yaml, model-cache-daemonset.yaml
services/     upload-api-svc, preprocessor-svc, inference-svc, storage-svc .yaml
scripts/      test-pipeline.sh, make-configmap.sh, process-images.sh

FABRIC Files:
playbook/     Playbooks to run kubectl and other commands on every node
templates/    Templates for the .yml files
home/fabric   entrypoint.sh (.sh file to run the jupyter notebooker cluster for verification.)

Other Files:
architecture/ Figure 1 architecture diagram and Figure 2 data-flow diagram
images/       Folder to place images for processing through the pipeline
evidence/ Screenshots proving the live run (nodes, detections, persistence, self-healing, scaling)
technical_report_Final_Yates.pdf Final technical report
```

## Steps to Deploy (Only in node1)

```bash
kubectl apply -f configmaps/
kubectl apply -f deployments/
kubectl apply -f services/
kubectl apply -f persistance_storage/
kubectl get deploy,pods,svc -o wide 
```

## Accessing the external Service

`upload-api-svc` is a NodePort service on port **30080** of every node.

```bash
# from node1
./scripts/test-pipeline.sh                                  # generates a tiny PNG and runs the full flow
./scripts/test-pipeline.sh mypicture.jpg                    # or use your own JPEG/PNG

# manual
curl -F image=@mypicture.jpg http://localhost:30080/images  # -> 202 {"id": "<uuid>"}
curl http://localhost:30080/images/<uuid>/result            # -> 202 while processing, 200 with JSON when done
```

## Evidence/proof:
```bash
kubectl get deploy,pods,svc
kubectl scale deployment inference --replicas=5 && kubectl get pods -l app=inference
kubectl scale deployment inference --replicas=3 && kubectl get pods -l app=inference
kubectl delete pod <one-inference-pod-name>
kubectl get pods -l app=inference -w
kubectl get deploy inference
```
### Evidence 1: Overview of the Cluster
<img src="evidence/01_nodes.png" width="650">
<img src="evidence/02_overview_ds_deploy_pods_svc.png" width="650">
<img src="evidence/03_storageclass_pv_pvc.png" width="650">

### Evidence 2 End-to-end detections:
<img src="evidence/04a_e2e_detections_dog_eagle.png" width="650">
<img src="evidence/04b_e2e_detections_eagle_horses_person.png" width="650">

### Evidence 3: Sidecar, logs and metrics
<img src="evidence/05_sidecar_access_logger.png" width="650">
<img src="evidence/06_inference_logs.png" width="650">
<img src="evidence/07_metrics_top.png" width="650">
<img src="evidence/08_probes_resources.png" width="650">

### Evidence 4: Persistence, self-healing and scaling
<img src="evidence/09_persistence_test.png" width="650">
<img src="evidence/10_self_healing.png" width="650">
<img src="evidence/11_scaling.png" width="650">

## Sidecar rationale
Each inference Pod runs an access-logger sidecar (busybox) next to the inference container. The two containers share an emptyDir volume: inference appends one line for every request. The sidecar streams that file to stdout so you can read it with `kubectl logs <pod> -c access-logger`. The request logging stays separate from the inference code. You can also replace or upgrade the logger such as a metrics exporter, without changing or restarting the model container. On which the logs show any of the three replicas served each request.

## Known limitations 

- Deleting the storage Pod does not erase uploads or results: the data lives on the PersistentVolumeClaim (storage-pvc), and the replacement Pod remounts it on node2.
- Inference runs the real MobileNet-SSD model (OpenCV DNN, Caffe), served from the model-cache DaemonSet.
