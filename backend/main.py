from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional
from qdrant_client import QdrantClient
from qdrant_client.models import Filter, FieldCondition, MatchValue
import os
from collections import defaultdict
import math

app = FastAPI(title="Drug Effect Mapper API")

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, specify your frontend URL
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Qdrant configuration
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", None)
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "tahoe_drug_signatures-jannik")
TARGET_CELL_LINE = os.getenv("TARGET_CELL_LINE", "CVCL_0023")

# Initialize Qdrant client
if QDRANT_API_KEY:
    qdrant_client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
else:
    qdrant_client = QdrantClient(url=QDRANT_URL)

# Pydantic models
class Drug(BaseModel):
    id: str
    name: str
    mechanism: Optional[str] = None
    cellTypes: Optional[List[str]] = None

class DrugSimilarity(BaseModel):
    drugId: str
    similarity: float

class NetworkNode(BaseModel):
    id: str
    name: str
    x: Optional[float] = None
    y: Optional[float] = None
    size: Optional[int] = None
    mechanism: Optional[str] = None

class NetworkEdge(BaseModel):
    source: str
    target: str
    similarity: float

class NetworkData(BaseModel):
    nodes: List[NetworkNode]
    edges: List[NetworkEdge]


def get_drug_id_from_name(drug_name: str) -> str:
    """Convert drug name to ID format (same as hash used in Qdrant)"""
    return f"{TARGET_CELL_LINE}_{drug_name}"


def get_point_id(drug_name: str) -> int:
    """
    Generate Qdrant point ID from drug name.
    Matches the hash function used in the upload script.
    
    Note: Python's hash() function is deterministic within a process,
    but may vary across different Python runs due to hash randomization.
    For production, consider using hashlib for deterministic hashing.
    """
    return abs(hash(get_drug_id_from_name(drug_name)))


@app.get("/api/drugs", response_model=List[Drug])
async def get_drugs():
    """Fetch all drugs from Qdrant collection"""
    try:
        # Scroll through all points in the collection
        points, _ = qdrant_client.scroll(
            collection_name=COLLECTION_NAME,
            limit=10000,  # Adjust based on your data size
            with_payload=True,
            with_vectors=False
        )
        
        drugs = []
        for point in points:
            payload = point.payload
            drug_name = payload.get("drug")
            if drug_name and drug_name != "DMSO_TF":  # Exclude DMSO baseline
                drugs.append(Drug(
                    id=drug_name,  # Using drug name as ID for simplicity
                    name=drug_name,
                    mechanism=None,  # Add if available in payload
                    cellTypes=[TARGET_CELL_LINE] if TARGET_CELL_LINE else None
                ))
        
        return drugs
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch drugs: {str(e)}")


@app.get("/api/drugs/{drug_id}", response_model=Drug)
async def get_drug(drug_id: str):
    """Fetch a single drug by ID"""
    try:
        # Create hash ID same way as in the upload script
        point_id = get_point_id(drug_id)
        
        points = qdrant_client.retrieve(
            collection_name=COLLECTION_NAME,
            ids=[point_id],
            with_payload=True,
            with_vectors=False
        )
        
        if not points:
            raise HTTPException(status_code=404, detail=f"Drug '{drug_id}' not found")
        
        payload = points[0].payload
        return Drug(
            id=drug_id,
            name=drug_id,
            mechanism=None,
            cellTypes=[TARGET_CELL_LINE] if TARGET_CELL_LINE else None
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch drug: {str(e)}")


@app.get("/api/similar/{drug_id}", response_model=List[DrugSimilarity])
async def get_similar_drugs(
    drug_id: str,
    threshold: float = Query(0.5, ge=0.0, le=1.0),
    limit: int = Query(50, ge=1, le=200)
):
    """Find similar drugs using cosine similarity search in Qdrant"""
    try:
        # Get the query drug's vector
        query_point_id = get_point_id(drug_id)
        
        query_points = qdrant_client.retrieve(
            collection_name=COLLECTION_NAME,
            ids=[query_point_id],
            with_payload=True,
            with_vectors=True
        )
        
        if not query_points:
            raise HTTPException(status_code=404, detail=f"Drug '{drug_id}' not found")
        
        query_vector = query_points[0].vector
        
        # Search for similar vectors
        search_results = qdrant_client.search(
            collection_name=COLLECTION_NAME,
            query_vector=query_vector,
            limit=limit + 1,  # +1 to exclude the query drug itself
            score_threshold=threshold,
            with_payload=True
        )
        
        similarities = []
        for result in search_results:
            payload = result.payload
            result_drug = payload.get("drug")
            
            # Skip the query drug itself and DMSO baseline
            if result_drug and result_drug != drug_id and result_drug != "DMSO_TF":
                # Qdrant returns cosine similarity as score (higher = more similar)
                similarities.append(DrugSimilarity(
                    drugId=result_drug,
                    similarity=float(result.score)
                ))
        
        return similarities
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to find similar drugs: {str(e)}")


@app.get("/api/network", response_model=NetworkData)
async def get_network_data(
    threshold: float = Query(0.5, ge=0.0, le=1.0)
):
    """Generate network graph data with all drugs and their similarities"""
    try:
        # Get all drugs
        points, _ = qdrant_client.scroll(
            collection_name=COLLECTION_NAME,
            limit=10000,
            with_payload=True,
            with_vectors=True
        )
        
        # Filter out DMSO and build drug list
        drug_vectors = {}
        drug_names = []
        
        for point in points:
            payload = point.payload
            drug_name = payload.get("drug")
            if drug_name and drug_name != "DMSO_TF":
                drug_vectors[drug_name] = point.vector
                drug_names.append(drug_name)
        
        if not drug_names:
            return NetworkData(nodes=[], edges=[])
        
        # Create nodes with circular layout
        nodes = []
        num_drugs = len(drug_names)
        radius = 300
        center_x, center_y = 400, 350
        
        for i, drug_name in enumerate(drug_names):
            angle = (2 * math.pi * i) / num_drugs
            nodes.append(NetworkNode(
                id=drug_name,
                name=drug_name,
                x=center_x + radius * math.cos(angle),
                y=center_y + radius * math.sin(angle),
                size=20,
                mechanism=None
            ))
        
        # Compute pairwise similarities using Qdrant search
        # Build similarity map to avoid duplicate edges
        similarity_map = defaultdict(dict)
        added_edges = set()
        
        for source_drug in drug_names:
            source_vector = drug_vectors[source_drug]
            
            # Search for similar drugs
            search_results = qdrant_client.search(
                collection_name=COLLECTION_NAME,
                query_vector=source_vector,
                limit=num_drugs + 10,  # Get enough results
                score_threshold=threshold,
                with_payload=True
            )
            
            for result in search_results:
                payload = result.payload
                target_drug = payload.get("drug")
                
                # Skip self, DMSO, and already processed edges
                if (target_drug and 
                    target_drug != source_drug and 
                    target_drug != "DMSO_TF" and
                    target_drug in drug_names):
                    
                    edge_key = tuple(sorted([source_drug, target_drug]))
                    if edge_key not in added_edges:
                        added_edges.add(edge_key)
                        similarity_map[source_drug][target_drug] = float(result.score)
        
        # Build edges from similarity map
        edges = []
        for source, targets in similarity_map.items():
            for target, similarity in targets.items():
                edges.append(NetworkEdge(
                    source=source,
                    target=target,
                    similarity=similarity
                ))
        
        return NetworkData(nodes=nodes, edges=edges)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate network data: {str(e)}")


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    try:
        # Test Qdrant connection
        collections = qdrant_client.get_collections()
        return {
            "status": "healthy",
            "qdrant_connected": True,
            "collection": COLLECTION_NAME
        }
    except Exception as e:
        return {
            "status": "unhealthy",
            "qdrant_connected": False,
            "error": str(e)
        }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

