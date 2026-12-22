"""
Firestore repository for sensor metadata operations.
Provides validation and metadata retrieval functions that maintain
Firestore metadata operations with standardized response formats.
"""
import os
import sys
import logging
import time
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Dict, Any, List
from zoneinfo import ZoneInfo
from google.cloud.firestore import AsyncClient, SERVER_TIMESTAMP
from google.cloud.exceptions import NotFound

# Add project root to path to import auth module
project_root = Path(__file__).parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from auth.firestore_config import get_client
from .firestore_batch import FirestoreBatchWriter

# Set up logger
logger = logging.getLogger(__name__)

# Collection name for sensors
SENSORS_COLLECTION = "sensors"
DEVICES_COLLECTION = "devices"


class DeviceOwnerMismatchError(ValueError):
    """The requested owner does not own the stored device."""


async def get_device(owner: str, mac_address: str, full: bool = False) -> Dict[str, Any]:
    """Read one device by MAC, enforcing its stored owner without any writes."""
    client = await get_client()
    snapshot = await client.collection(DEVICES_COLLECTION).document(mac_address).get()
    if not snapshot.exists:
        raise NotFound(f"Device not found: {mac_address}")
    document = snapshot.to_dict() or {}
    if document.get("owner") != owner:
        raise DeviceOwnerMismatchError("Device owner does not match requested owner")

    health = document.get("health") or {}
    last_seen = document.get("last_seen")
    if isinstance(last_seen, datetime):
        if last_seen.tzinfo is None or last_seen.utcoffset() is None:
            raise ValueError("Device last_seen must be timezone-aware")
        device_zone = ZoneInfo(health.get("time_zone") or "UTC")
        last_seen = last_seen.astimezone(device_zone).strftime("%Y-%m-%dT%H:%M:%S")

    result = {
        "success": True,
        "owner": document["owner"],
        "mac_address": mac_address,
        "last_seen": last_seen,
    }
    if full:
        result = {**document, **result}
    else:
        result["health"] = {
            key: health[key]
            for key in ("disk_total_gb", "disk_free_gb", "disk_free_percent")
            if key in health
        }
    return _serialize_firestore_sensor(result)


def _device_stream_state(document: Dict[str, Any]) -> Dict[str, Any]:
    """Derive lease state at read time; never persist active/countdown flags."""
    open_until = (document.get("stream") or {}).get("open_until")
    remaining = 0
    if open_until is not None:
        remaining = max(0, math.ceil((open_until - datetime.now(timezone.utc)).total_seconds()))
    return {
        "active": remaining > 0,
        "open_until": open_until,
        "remaining_seconds": remaining,
    }


async def device_heartbeat(
    owner: str, mac_address: str, hostname: str, health: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Upsert device presence without ever writing or initializing stream fields."""
    client = await get_client()
    doc_ref = client.collection(DEVICES_COLLECTION).document(mac_address)
    updates = {
        "mac_address": mac_address,
        "owner": owner,
        "hostname": hostname,
        "last_seen": SERVER_TIMESTAMP,
    }
    if health:
        updates["health"] = health
    # No read/modify/write of stream: concurrent lease writes remain untouched.
    await doc_ref.set(updates, merge=True)
    snapshot = await doc_ref.get()
    return {
        "success": True,
        "owner": owner,
        "mac_address": mac_address,
        "stream": _device_stream_state(snapshot.to_dict() or {}),
    }


async def set_device_stream(
    owner: str, mac_address: str, duration_seconds: int
) -> Dict[str, Any]:
    """Replace a lease using backend UTC time; zero expires it immediately.

    Upserts allow control before the first heartbeat. Concurrent stream commands
    use last-write-wins semantics. Identity/presence/health fields are preserved.
    """
    client = await get_client()
    doc_ref = client.collection(DEVICES_COLLECTION).document(mac_address)
    open_until = datetime.now(timezone.utc) + timedelta(seconds=duration_seconds)
    await doc_ref.set(
        {
            "owner": owner,
            "mac_address": mac_address,
            "stream": {"open_until": open_until},
        },
        merge=True,
    )
    snapshot = await doc_ref.get()
    return {
        "success": True,
        "owner": owner,
        "mac_address": mac_address,
        "stream": _device_stream_state(snapshot.to_dict() or {}),
    }


def _normalize_label_for_read(raw: Any) -> List[str]:
    """
    Normalize Firestore `label` for API: legacy documents may store a string;
    new documents use a list of strings.
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if x is not None and str(x).strip()]
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    return []


def _normalize_label_for_write(value: Any) -> List[str]:
    """
    Normalize client `label` update: accept str (legacy), list of str, or empty.
    """
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x).strip() for x in value if x is not None and str(x).strip()]
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    return []


def _create_base_sensor_document(owner: str, mac: str, lla: str) -> Dict[str, Any]:
    """
    Create a base sensor document with minimal required fields.
    This is used when a new sensor is registered via Ping message.
    
    Args:
        owner: Owner/hostname (e.g., "f4d_test")
        mac: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value (document ID)
    
    Returns:
        dict: Base document structure with minimal defaults
    """
    return {
        "owner": owner,
        "mac": mac,
        "lla": lla,
        # Experiment fields (flat, not nested)
        "exp_id": "",
        "exp_name": "",
        "exp_location": None,
        "label": [],
        "label_options": [],
        "location": None,
        "rfid": "",
        "coordinates": {
            "x": None,
            "y": None,
            "z": None
        },
        "frequency": None,
        # Sensor fields (flat, not nested)
        "is_active": True,
        "is_valid": True,
        "active_exp": False,  # Default to False until explicitly set
        # Alerts (nested)
        "alerts": {
            "alerted": False,
            "battery_percentage": None,
            "email_sent": False
        },
        # Last package data (nested, extendable object)
        "last_package": {},
        # Timestamps - use SERVER_TIMESTAMP for consistency
        "last_seen": SERVER_TIMESTAMP,
        "exp_started_at": None,
        "exp_ended_at": None,
        "created_at": SERVER_TIMESTAMP,
        "updated_at": SERVER_TIMESTAMP
    }


def _map_firestore_to_api_format(doc_data: Dict[str, Any], lla: str) -> Dict[str, Any]:
    """
    Map Firestore document structure to standardized API format.
    This ensures compatibility with the frontend.
    
    Args:
        doc_data: Firestore document data
        lla: LLA value (document ID)
    
    Returns:
        dict: Mapped data in API format
    """
    # Extract nested fields (coordinates and alerts are nested)
    coordinates = doc_data.get("coordinates") or {}
    alerts = doc_data.get("alerts", {})
    
    # Map to API format (matching the expected frontend structure)
    # Note: Exp_ID in Firestore may be a string (e.g., "EXP_001") while the API may expect integers.
    # The frontend should handle both formats. If conversion is needed, it can be done here.
    exp_id = doc_data.get("exp_id", "")
    # Try to convert to int if it's numeric, otherwise keep as string
    try:
        if isinstance(exp_id, str) and exp_id.isdigit():
            exp_id = int(exp_id)
    except (ValueError, AttributeError):
        pass  # Keep as string if conversion fails
    
    mapped = {
        "Owner": doc_data.get("owner", ""),
        "Mac_Address": doc_data.get("mac", ""),
        "LLA": lla,  # Use the document ID (LLA)
        "Exp_ID": exp_id,
        "Exp_Name": doc_data.get("exp_name", ""),
        "Exp_Location": doc_data.get("exp_location", ""),
        "Active_Exp": doc_data.get("active_exp", False),
        "Label": _normalize_label_for_read(doc_data.get("label")),
        "Label_Options": doc_data.get("label_options", []),
        "Location": doc_data.get("location", ""),
        "RFID": doc_data.get("rfid", ""),
        "Coordinates_X": coordinates.get("x") if isinstance(coordinates, dict) and coordinates.get("x") is not None else 0,
        "Coordinates_Y": coordinates.get("y") if isinstance(coordinates, dict) and coordinates.get("y") is not None else 0,
        "Coordinates_Z": coordinates.get("z") if isinstance(coordinates, dict) and coordinates.get("z") is not None else 0,
        "Frequency": doc_data.get("frequency", None),  # May not exist in Firestore
        "Is_Active": doc_data.get("is_active", False),
        "Is_Valid": doc_data.get("is_valid", False),
        "Alerted": alerts.get("alerted", False),
        "Battery_Percentage": alerts.get("battery_percentage", None),
        "Email_Sent": alerts.get("email_sent", False),
        # Nested last telemetry/package payload (Firestore: last_package)
        "Last_Package": doc_data.get("last_package") if doc_data.get("last_package") is not None else {},
        "Time_Zone": doc_data.get("time_zone", ""),
    }
    
    # Handle Timestamp fields - convert to ISO format strings
    # Firestore Timestamps are converted to datetime objects by the client
    from datetime import datetime
    
    last_seen = doc_data.get("last_seen")
    if last_seen:
        if isinstance(last_seen, datetime):
            mapped["Last_Seen"] = last_seen.isoformat()
        else:
            mapped["Last_Seen"] = str(last_seen)
    
    exp_started_at = doc_data.get("exp_started_at")
    if exp_started_at:
        if isinstance(exp_started_at, datetime):
            mapped["Exp_Started_At"] = exp_started_at.isoformat()
        else:
            mapped["Exp_Started_At"] = str(exp_started_at)
    
    exp_ended_at = doc_data.get("exp_ended_at")
    if exp_ended_at:
        if isinstance(exp_ended_at, datetime):
            mapped["Exp_Ended_At"] = exp_ended_at.isoformat()
        else:
            mapped["Exp_Ended_At"] = str(exp_ended_at)
    
    created_at = doc_data.get("created_at")
    if created_at:
        if isinstance(created_at, datetime):
            mapped["Created_At"] = created_at.isoformat()
        else:
            mapped["Created_At"] = str(created_at)
    
    updated_at = doc_data.get("updated_at")
    if updated_at:
        if isinstance(updated_at, datetime):
            mapped["Updated_At"] = updated_at.isoformat()
        else:
            mapped["Updated_At"] = str(updated_at)
    
    return mapped


def _serialize_firestore_sensor(doc_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Return a canonical, non-mutating copy of a Firestore sensor document.

    Unlike the legacy API mapper, this preserves stored field names, nested
    objects, explicit nulls, zero values, and missing fields.
    """
    return dict(doc_data)


async def validate_sensor_lla(hostname: str, mac_address: str, lla: str) -> Dict[str, Any]:
    """
    Validate if LLA exists in Firestore and matches hostname and mac_address.
    
    Validation rules:
    - Document must exist in sensors/{LLA}
    - owner must match hostname
    - mac must match mac_address
    
    Args:
        hostname: Owner/hostname (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value to validate (e.g., "fd002124b00ccf7399b")
    
    Returns:
        dict: Validation result with keys:
            - is_valid (bool): True if LLA found and matches, False otherwise
            - message (str): Human-readable message
            - error (str or None): Error message if validation failed
    """
    operation_start = time.time()
    logger.info(
        f"[VALIDATE_SENSOR_LLA] Starting validation | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )
    
    try:
        # Get Firestore client
        client_start = time.time()
        db = await get_client()
        client_duration = time.time() - client_start
        logger.debug(f"[VALIDATE_SENSOR_LLA] Client obtained | Duration: {client_duration:.3f}s")
        
        # Get document reference: sensors/{LLA}
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        
        # Fetch document
        query_start = time.time()
        doc = await doc_ref.get()
        query_duration = time.time() - query_start
        
        if not doc.exists:
            # Document doesn't exist
            total_duration = time.time() - operation_start
            logger.info(
                f"[VALIDATE_SENSOR_LLA] Validation failed - LLA not found | "
                f"Query duration: {query_duration:.3f}s | "
                f"Total duration: {total_duration:.3f}s"
            )
            return {
                "is_valid": False,
                "message": "LLA not found in metadata",
                "error": None
            }
        
        # Document exists - validate owner and mac
        doc_data = doc.to_dict()
        doc_owner = doc_data.get("owner", "")
        doc_mac = doc_data.get("mac", "")
        
        if doc_owner != hostname:
            total_duration = time.time() - operation_start
            logger.warning(
                f"[VALIDATE_SENSOR_LLA] Validation failed - owner mismatch | "
                f"Expected: {hostname} | "
                f"Found: {doc_owner} | "
                f"Query duration: {query_duration:.3f}s | "
                f"Total duration: {total_duration:.3f}s"
            )
            return {
                "is_valid": False,
                "message": f"Owner mismatch: expected '{hostname}', found '{doc_owner}'",
                "error": None
            }
        
        if doc_mac != mac_address:
            total_duration = time.time() - operation_start
            logger.warning(
                f"[VALIDATE_SENSOR_LLA] Validation failed - MAC mismatch | "
                f"Expected: {mac_address} | "
                f"Found: {doc_mac} | "
                f"Query duration: {query_duration:.3f}s | "
                f"Total duration: {total_duration:.3f}s"
            )
            return {
                "is_valid": False,
                "message": f"MAC address mismatch: expected '{mac_address}', found '{doc_mac}'",
                "error": None
            }
        
        # All validations passed
        total_duration = time.time() - operation_start
        logger.info(
            f"[VALIDATE_SENSOR_LLA] Validation successful | "
            f"Query duration: {query_duration:.3f}s | "
            f"Total duration: {total_duration:.3f}s"
        )
        return {
            "is_valid": True,
            "message": "LLA found in metadata",
            "error": None
        }
    
    except NotFound:
        # Document not found
        total_duration = time.time() - operation_start
        logger.warning(
            f"[VALIDATE_SENSOR_LLA] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        return {
            "is_valid": False,
            "message": "LLA not found in metadata",
            "error": None
        }
    except Exception as e:
        error_msg = f"Firestore error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[VALIDATE_SENSOR_LLA] Firestore error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "is_valid": False,
            "message": "Validation failed",
            "error": error_msg
        }


async def get_sensor_metadata(
    hostname: str,
    mac_address: str,
    lla: str
) -> Dict[str, Any]:
    """
    Get sensor metadata from Firestore for a specific LLA.
    
    Args:
        hostname: Owner/hostname (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value (document ID)
    
    Returns:
        dict: Response in standardized API format:
            - success (bool): True if successful
            - count (int): Number of records (always 1 or 0 for single LLA)
            - data (list): List of mapped metadata records
            - project, dataset, table, full_table: For backward compatibility
    
    Raises:
        NotFound: If document doesn't exist
        ValueError: If owner or mac doesn't match
    """
    operation_start = time.time()
    logger.info(
        f"[GET_SENSOR_METADATA] Starting query | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Get document reference: sensors/{LLA}
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        doc = await doc_ref.get()
        
        if not doc.exists:
            raise NotFound(f"Document not found: sensors/{lla}")
        
        doc_data = doc.to_dict()
        
        # Validate owner and mac (same as validation)
        doc_owner = doc_data.get("owner", "")
        doc_mac = doc_data.get("mac", "")
        
        if doc_owner != hostname:
            raise ValueError(f"Owner mismatch: expected '{hostname}', found '{doc_owner}'")
        
        if doc_mac != mac_address:
            raise ValueError(f"MAC address mismatch: expected '{mac_address}', found '{doc_mac}'")
        
        # Map to API format
        mapped_data = _map_firestore_to_api_format(doc_data, lla)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_SENSOR_METADATA] Query completed | "
            f"Count: 1 | "
            f"Total duration: {total_duration:.3f}s"
        )
        
        # Return in standardized API format
        # Note: Firestore doesn't have project/dataset/table concepts,
        # but we include these fields for backward compatibility
        project_id = os.getenv("GCP_PROJECT_ID", "unknown")
        return {
            "success": True,
            "project": project_id,
            "dataset": hostname,  # Use hostname as dataset for compatibility
            "table": f"{mac_address}_metadata",  # Use mac_address_metadata as table name
            "full_table": f"{project_id}.{hostname}.{mac_address}_metadata",
            "count": 1,
            "data": [mapped_data]
        }
    
    except NotFound as e:
        total_duration = time.time() - operation_start
        logger.warning(
            f"[GET_SENSOR_METADATA] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise
    except Exception as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_SENSOR_METADATA] Error | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise


async def get_sensor_metadata_canonical(
    hostname: str,
    mac_address: str,
    lla: str
) -> Dict[str, Any]:
    """
    Get one sensor using its canonical Firestore document structure.

    This intentionally mirrors get_sensor_metadata validation and response
    wrapping while bypassing the legacy PascalCase/flattening mapper.
    """
    operation_start = time.time()
    logger.info(
        f"[GET_SENSOR_METADATA_CANONICAL] Starting query | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )

    try:
        db = await get_client()
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        doc = await doc_ref.get()

        if not doc.exists:
            raise NotFound(f"Document not found: sensors/{lla}")

        doc_data = doc.to_dict()
        doc_owner = doc_data.get("owner", "")
        doc_mac = doc_data.get("mac", "")

        if doc_owner != hostname:
            raise ValueError(f"Owner mismatch: expected '{hostname}', found '{doc_owner}'")

        if doc_mac != mac_address:
            raise ValueError(f"MAC address mismatch: expected '{mac_address}', found '{doc_mac}'")

        canonical_data = _serialize_firestore_sensor(doc_data)

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_SENSOR_METADATA_CANONICAL] Query completed | "
            f"Count: 1 | "
            f"Total duration: {total_duration:.3f}s"
        )

        project_id = os.getenv("GCP_PROJECT_ID", "unknown")
        return {
            "success": True,
            "project": project_id,
            "dataset": hostname,
            "table": f"{mac_address}_metadata",
            "full_table": f"{project_id}.{hostname}.{mac_address}_metadata",
            "count": 1,
            "data": [canonical_data]
        }

    except NotFound:
        total_duration = time.time() - operation_start
        logger.warning(
            f"[GET_SENSOR_METADATA_CANONICAL] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise
    except Exception as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_SENSOR_METADATA_CANONICAL] Error | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise


async def get_sensor_metadata_by_lla(lla: str) -> Dict[str, Any]:
    """
    Get sensor metadata from Firestore for a specific LLA without owner/MAC validation.

    Args:
        lla: LLA value (document ID)

    Returns:
        dict: Response in standardized API format:
            - success (bool): True if successful
            - count (int): Number of records (always 1 for single LLA)
            - data (list): List with one mapped metadata record
            - project, dataset, table, full_table: Compatibility fields

    Raises:
        NotFound: If document doesn't exist
    """
    operation_start = time.time()
    logger.info(f"[GET_SENSOR_METADATA_BY_LLA] Starting query | LLA: {lla}")

    try:
        db = await get_client()

        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        doc = await doc_ref.get()

        if not doc.exists:
            raise NotFound(f"Document not found: sensors/{lla}")

        doc_data = doc.to_dict()
        mapped_data = _map_firestore_to_api_format(doc_data, lla)

        owner = str(doc_data.get("owner", "") or "")
        mac_address = str(doc_data.get("mac", "") or "")

        project_id = os.getenv("GCP_PROJECT_ID", "unknown")
        table_name = f"{mac_address}_metadata" if mac_address else "_metadata"

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_SENSOR_METADATA_BY_LLA] Query completed | "
            f"Owner: {owner or 'None'} | "
            f"MAC: {mac_address or 'None'} | "
            f"Duration: {total_duration:.3f}s"
        )

        return {
            "success": True,
            "project": project_id,
            "dataset": owner,
            "table": table_name,
            "full_table": f"{project_id}.{owner}.{table_name}",
            "count": 1,
            "data": [mapped_data]
        }

    except NotFound:
        total_duration = time.time() - operation_start
        logger.warning(
            f"[GET_SENSOR_METADATA_BY_LLA] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise
    except Exception as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_SENSOR_METADATA_BY_LLA] Error | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise


async def get_all_sensors_metadata(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Get all sensors metadata from Firestore filtered by owner and mac_address.
    
    Args:
        owner: Owner identifier (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        exp_name: Optional experiment name for exact match filtering
    
    Returns:
        dict: Response in standardized API format:
            - success (bool): True if successful
            - count (int): Number of records found
            - data (list): List of mapped metadata records
            - project, dataset, table, full_table: For backward compatibility
    
    Raises:
        Exception: If Firestore error occurs
    """
    operation_start = time.time()
    logger.info(
        f"[GET_ALL_SENSORS_METADATA] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"Exp_Name: {exp_name or 'None'}"
    )
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Build query: sensors collection filtered by owner and mac
        query = db.collection(SENSORS_COLLECTION).where("owner", "==", owner).where("mac", "==", mac_address)
        
        # Add exp_name filter if provided
        if exp_name is not None:
            query = query.where("exp_name", "==", exp_name)
        
        # Execute query
        query_start = time.time()
        docs = query.stream()
        query_duration = time.time() - query_start
        
        # Convert async generator to list
        doc_list = []
        async for doc in docs:
            doc_list.append(doc)
        
        # Map documents to API format
        mapped_data_list = []
        for doc in doc_list:
            doc_data = doc.to_dict()
            lla = doc.id  # Document ID is the LLA
            mapped_data = _map_firestore_to_api_format(doc_data, lla)
            mapped_data_list.append(mapped_data)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_ALL_SENSORS_METADATA] Query completed | "
            f"Count: {len(mapped_data_list)} | "
            f"Query duration: {query_duration:.3f}s | "
            f"Total duration: {total_duration:.3f}s"
        )
        
        # Return in standardized API format
        project_id = os.getenv("GCP_PROJECT_ID", "unknown")
        return {
            "success": True,
            "project": project_id,
            "dataset": owner,  # Use owner as dataset for compatibility
            "table": f"{mac_address}_metadata",  # Use mac_address_metadata as table name
            "full_table": f"{project_id}.{owner}.{mac_address}_metadata",
            "count": len(mapped_data_list),
            "data": mapped_data_list
        }
    
    except Exception as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_ALL_SENSORS_METADATA] Error | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise


async def get_all_sensors_metadata_canonical(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Get sensors using their canonical Firestore document structure.

    Query parameters, filtering, and the outer response wrapper mirror
    get_all_sensors_metadata; only per-document serialization differs.
    """
    operation_start = time.time()
    logger.info(
        f"[GET_ALL_SENSORS_METADATA_CANONICAL] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"Exp_Name: {exp_name or 'None'}"
    )

    try:
        db = await get_client()
        query = db.collection(SENSORS_COLLECTION).where("owner", "==", owner).where("mac", "==", mac_address)

        if exp_name is not None:
            query = query.where("exp_name", "==", exp_name)

        query_start = time.time()
        docs = query.stream()
        query_duration = time.time() - query_start

        canonical_data_list = []
        async for doc in docs:
            canonical_data_list.append(_serialize_firestore_sensor(doc.to_dict()))

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_ALL_SENSORS_METADATA_CANONICAL] Query completed | "
            f"Count: {len(canonical_data_list)} | "
            f"Query duration: {query_duration:.3f}s | "
            f"Total duration: {total_duration:.3f}s"
        )

        project_id = os.getenv("GCP_PROJECT_ID", "unknown")
        return {
            "success": True,
            "project": project_id,
            "dataset": owner,
            "table": f"{mac_address}_metadata",
            "full_table": f"{project_id}.{owner}.{mac_address}_metadata",
            "count": len(canonical_data_list),
            "data": canonical_data_list
        }

    except Exception as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_ALL_SENSORS_METADATA_CANONICAL] Error | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise


async def get_last_package_metadata(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Same query and response shape as get_all_sensors_metadata, with Last_Package on each row
    (via _map_firestore_to_api_format). Intended for GET /GCP-FS/last-package.
    """
    return await get_all_sensors_metadata(owner, mac_address, exp_name)


async def get_last_package_metadata_canonical(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Same query and canonical response shape as get_all_sensors_metadata_canonical,
    with last_package preserved as stored (nested, untransformed). Intended for
    GET /GCP-FS/v2/last-package.
    """
    return await get_all_sensors_metadata_canonical(owner, mac_address, exp_name)


def _normalize_exp_started_at(value: Any) -> Optional[str]:
    """Normalize Firestore exp_started_at to an ISO string, or None if missing."""
    from datetime import datetime

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip()
    return text if text else None


def _resolve_exp_started_at(values: List[str]) -> Optional[str]:
    """
    Pick the most common exp_started_at; on a frequency tie, pick the earliest.
    """
    if not values:
        return None
    from collections import Counter

    counts = Counter(values)
    max_count = max(counts.values())
    tied = [value for value, count in counts.items() if count == max_count]
    return min(tied)


async def get_experiment_names(
    owner: str,
    mac_address: str
) -> Dict[str, Any]:
    """
    Get all experiment names with statistics from Firestore filtered by owner and mac_address.
    
    Args:
        owner: Owner identifier (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
    
    Returns:
        dict: Response with experiment statistics:
            - success (bool): True if successful
            - count (int): Number of unique experiments
            - experiments (list): List of experiment objects with:
                - exp_name (str): Experiment name
                - exp_status (str | null): Experiment status, null if missing
                - exp_started_at (str | null): Most common Exp_Started_At among
                  sensors (earliest on ties); null if none present
                - total_sensors (int): Total number of sensors in this experiment
                - active_count (int): Number of sensors with active_exp == True
                - replaced_count (int): Number of sensors with active_exp == False
                  (replaced sensors)
            - project, dataset, table: For backward compatibility
    
    Raises:
        Exception: If Firestore error occurs
    """
    operation_start = time.time()
    logger.info(
        f"[GET_EXPERIMENT_NAMES] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address}"
    )
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Build query: sensors collection filtered by owner and mac
        query = db.collection(SENSORS_COLLECTION).where("owner", "==", owner).where("mac", "==", mac_address)
        
        # Execute query
        query_start = time.time()
        docs = query.stream()
        query_duration = time.time() - query_start
        
        # Convert async generator to list
        doc_list = []
        async for doc in docs:
            doc_list.append(doc)
        
        # Group by exp_name and collect statistics
        experiments_dict = {}
        started_at_values: Dict[str, List[str]] = {}
        for doc in doc_list:
            doc_data = doc.to_dict()
            exp_name = doc_data.get("exp_name", "") or ""  # Handle None/empty
            
            # Initialize experiment entry if not exists
            if exp_name not in experiments_dict:
                experiments_dict[exp_name] = {
                    "exp_name": exp_name,
                    "exp_status": None,
                    "exp_started_at": None,
                    "total_sensors": 0,
                    "active_count": 0,
                    "replaced_count": 0
                }
                started_at_values[exp_name] = []
            
            # Keep first non-null exp_status found for this experiment
            if experiments_dict[exp_name]["exp_status"] is None:
                experiments_dict[exp_name]["exp_status"] = doc_data.get("exp_status", None)

            normalized_started = _normalize_exp_started_at(doc_data.get("exp_started_at"))
            if normalized_started is not None:
                started_at_values[exp_name].append(normalized_started)

            # Update statistics
            experiments_dict[exp_name]["total_sensors"] += 1
            active_exp = doc_data.get("active_exp", False)
            if active_exp:
                experiments_dict[exp_name]["active_count"] += 1
            else:
                experiments_dict[exp_name]["replaced_count"] += 1

        for exp_name, entry in experiments_dict.items():
            entry["exp_started_at"] = _resolve_exp_started_at(started_at_values.get(exp_name, []))
        
        # Convert to list
        experiments_list = list(experiments_dict.values())
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_EXPERIMENT_NAMES] Query completed | "
            f"Unique experiments: {len(experiments_list)} | "
            f"Query duration: {query_duration:.3f}s | "
            f"Total duration: {total_duration:.3f}s"
        )
        
        # Return in standardized API format
        project_id = os.getenv("GCP_PROJECT_ID", "unknown")
        return {
            "success": True,
            "project": project_id,
            "dataset": owner,  # Use owner as dataset for compatibility
            "table": f"{mac_address}_metadata",  # Use mac_address_metadata as table name
            "count": len(experiments_list),
            "experiments": experiments_list
        }
    
    except Exception as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_EXPERIMENT_NAMES] Error | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise


async def get_experiment_names_canonical(
    owner: str,
    mac_address: str
) -> Dict[str, Any]:
    """
    Same aggregation and response contract as get_experiment_names(). The response
    already uses lowercase field names and is not derived from
    _map_firestore_to_api_format(), so no transformation is needed for V2.

    Kept as a separate entry point (rather than calling get_experiment_names()
    directly from the V2 route) so future legacy-only changes to
    get_experiment_names() cannot silently affect V2 without an explicit review
    of this function. Intended for GET /GCP-FS/v2/metadata/experiments.
    """
    return await get_experiment_names(owner, mac_address)


async def register_sensor(
    hostname: str,
    mac_address: str,
    lla: str
) -> Dict[str, Any]:
    """
    Register a new sensor in Firestore.
    
    Behavior:
    - If document EXISTS: Return error (sensor already registered)
    - If document MISSING: Create new document with base schema
    
    Args:
        hostname: Owner/hostname (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value (document ID)
    
    Returns:
        dict: Operation result with keys:
            - success (bool): True if operation succeeded
            - status (str): "created" or "error"
            - message (str): Human-readable message
    """
    operation_start = time.time()
    logger.info(
        f"[REGISTER_SENSOR] Starting operation | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Get document reference: sensors/{LLA}
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        
        # Check if document exists
        doc = await doc_ref.get()
        
        if doc.exists:
            # Document already exists - return error
            total_duration = time.time() - operation_start
            logger.warning(
                f"[REGISTER_SENSOR] Document already exists | "
                f"LLA: {lla} | "
                f"Duration: {total_duration:.3f}s"
            )
            
            return {
                "success": False,
                "status": "error",
                "message": f"Sensor with LLA '{lla}' already exists. Use update endpoint instead."
            }
        else:
            # Document does not exist - create new document with base schema
            base_doc = _create_base_sensor_document(hostname, mac_address, lla)
            await doc_ref.set(base_doc)
            
            total_duration = time.time() - operation_start
            logger.info(
                f"[REGISTER_SENSOR] Document created | "
                f"LLA: {lla} | "
                f"Duration: {total_duration:.3f}s"
            )
            
            return {
                "success": True,
                "status": "created",
                "message": f"Created new sensor document for {lla}"
            }
    
    except Exception as e:
        error_msg = f"Firestore error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[REGISTER_SENSOR] Error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "success": False,
            "status": "error",
            "message": error_msg
        }


async def update_sensor_last_seen(
    hostname: str,
    mac_address: str,
    lla: str
) -> Dict[str, Any]:
    """
    Update existing sensor's last_seen timestamp.

    Behavior:
    - If document MISSING: Return error (sensor not found)
    - If document EXISTS and active_exp is True: Validate owner/mac match; return error on mismatch.
      Update only last_seen and updated_at.
    - If document EXISTS and active_exp is False: Update last_seen, updated_at, and optionally
      owner and mac (when hostname/mac_address are provided).
    
    Args:
        hostname: Owner/hostname (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value (document ID)
    
    Returns:
        dict: Operation result with keys:
            - success (bool): True if operation succeeded
            - status (str): "updated" or "error"
            - message (str): Human-readable message
    """
    operation_start = time.time()
    logger.info(
        f"[UPDATE_SENSOR_LAST_SEEN] Starting operation | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Get document reference: sensors/{LLA}
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        
        # Check if document exists
        doc = await doc_ref.get()
        
        if not doc.exists:
            # Document does not exist - return error
            total_duration = time.time() - operation_start
            logger.warning(
                f"[UPDATE_SENSOR_LAST_SEEN] Document not found | "
                f"LLA: {lla} | "
                f"Duration: {total_duration:.3f}s"
            )
            
            return {
                "success": False,
                "status": "error",
                "message": f"Sensor with LLA '{lla}' not found. Use register endpoint first."
            }
        
        # Read document data and compute is_active_exp
        doc_data = doc.to_dict()
        doc_owner = doc_data.get("owner", "")
        doc_mac = doc_data.get("mac", "")
        doc_active_exp = doc_data.get("active_exp", False)
        is_active_exp = doc_active_exp is True or (
            isinstance(doc_active_exp, str) and str(doc_active_exp).lower() == "true"
        )

        # Validate owner and mac when experiment is active
        if is_active_exp:
            if hostname and doc_owner != hostname:
                total_duration = time.time() - operation_start
                logger.warning(
                    f"[UPDATE_SENSOR_LAST_SEEN] Owner mismatch | "
                    f"Expected: {hostname}, Found: {doc_owner} | "
                    f"Duration: {total_duration:.3f}s"
                )
                return {
                    "success": False,
                    "status": "error",
                    "message": f"Owner mismatch: expected '{hostname}', found '{doc_owner}'"
                }

            if mac_address and doc_mac != mac_address:
                total_duration = time.time() - operation_start
                logger.warning(
                    f"[UPDATE_SENSOR_LAST_SEEN] MAC mismatch | "
                    f"Expected: {mac_address}, Found: {doc_mac} | "
                    f"Duration: {total_duration:.3f}s"
                )
                return {
                    "success": False,
                    "status": "error",
                    "message": f"MAC address mismatch: expected '{mac_address}', found '{doc_mac}'"
                }

        # Build update payload
        firestore_updates = {
            "last_seen": SERVER_TIMESTAMP,
            "updated_at": SERVER_TIMESTAMP,
        }
        if not is_active_exp:
            if hostname:
                firestore_updates["owner"] = hostname
            if mac_address:
                firestore_updates["mac"] = mac_address

        await doc_ref.update(firestore_updates)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[UPDATE_SENSOR_LAST_SEEN] Document updated | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        return {
            "success": True,
            "status": "updated",
            "message": f"Updated last_seen timestamp for sensor {lla}"
        }
    
    except Exception as e:
        error_msg = f"Firestore error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[UPDATE_SENSOR_LAST_SEEN] Error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "success": False,
            "status": "error",
            "message": error_msg
        }


async def delete_sensor(
    hostname: str,
    mac_address: str,
    lla: str
) -> Dict[str, Any]:
    """
    Hard-delete an existing sensor document from Firestore.

    Behavior:
    - If document MISSING: Return not_found error
    - If document EXISTS: Validate owner/mac match and delete on success
    """
    operation_start = time.time()
    logger.info(
        f"[DELETE_SENSOR] Starting operation | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )

    try:
        db = await get_client()
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        doc = await doc_ref.get()

        if not doc.exists:
            total_duration = time.time() - operation_start
            logger.warning(
                f"[DELETE_SENSOR] Document not found | "
                f"LLA: {lla} | "
                f"Duration: {total_duration:.3f}s"
            )
            return {
                "success": False,
                "status": "not_found",
                "message": f"Sensor with LLA '{lla}' not found."
            }

        doc_data = doc.to_dict()
        doc_owner = doc_data.get("owner", "")
        doc_mac = doc_data.get("mac", "")

        if doc_owner != hostname:
            total_duration = time.time() - operation_start
            logger.warning(
                f"[DELETE_SENSOR] Owner mismatch | "
                f"Expected: {hostname}, Found: {doc_owner} | "
                f"Duration: {total_duration:.3f}s"
            )
            return {
                "success": False,
                "status": "mismatch",
                "message": f"Owner mismatch: expected '{hostname}', found '{doc_owner}'"
            }

        if doc_mac != mac_address:
            total_duration = time.time() - operation_start
            logger.warning(
                f"[DELETE_SENSOR] MAC mismatch | "
                f"Expected: {mac_address}, Found: {doc_mac} | "
                f"Duration: {total_duration:.3f}s"
            )
            return {
                "success": False,
                "status": "mismatch",
                "message": f"MAC address mismatch: expected '{mac_address}', found '{doc_mac}'"
            }

        await doc_ref.delete()

        total_duration = time.time() - operation_start
        logger.info(
            f"[DELETE_SENSOR] Document deleted | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        return {
            "success": True,
            "status": "deleted",
            "message": f"Deleted sensor document for {lla}"
        }

    except Exception as e:
        error_msg = f"Firestore error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[DELETE_SENSOR] Error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "success": False,
            "status": "error",
            "message": error_msg
        }


async def _owner_mac_has_registered_sensors(
    db: AsyncClient,
    owner: str,
    mac_address: str
) -> bool:
    """Return whether Firestore contains a sensor for one owner/MAC pair."""
    query = (
        db.collection(SENSORS_COLLECTION)
        .where("owner", "==", owner)
        .where("mac", "==", mac_address)
    )
    async for _ in query.stream():
        return True
    return False


def _ordered_unique(values: List[Any]) -> List[Any]:
    """Remove duplicates while preserving submitted order."""
    result = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


def _build_lla_mismatch_result(
    owner: str,
    mac_address: str,
    updated_llas: List[Any],
    failed_llas: List[Any],
    total_operations: Optional[int] = None
) -> Dict[str, Any]:
    """Build the compact public response for missing-LLA mismatch failures."""
    ordered_updated = _ordered_unique(updated_llas)
    ordered_failed = _ordered_unique(failed_llas)
    display_values = [str(lla) for lla in ordered_failed]

    if len(display_values) == 1:
        message = f"LLA value {display_values[0]} is not registered for this device"
    elif len(display_values) == 2:
        message = (
            f"LLA values {display_values[0]} and {display_values[1]} "
            f"are not registered for this device"
        )
    else:
        joined_values = f"{', '.join(display_values[:-1])}, and {display_values[-1]}"
        message = f"LLA values {joined_values} are not registered for this device"

    result = {
        "success": False,
        "status": "partial_success" if ordered_updated else "error",
        "error": "LLA_MISMATCH",
        "owner": owner,
        "mac_address": mac_address,
        "updated_llas": ordered_updated,
        "failed_llas": ordered_failed,
        "message": message
    }
    if total_operations is not None:
        result["total_operations"] = total_operations
    return result


async def update_sensor_metadata(
    hostname: str,
    mac_address: str,
    lla: str,
    updates: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Update sensor metadata in Firestore with flexible field updates.
    
    This function allows updating any combination of sensor fields.
    Only the fields provided in the updates dict will be modified.
    
    Args:
        hostname: Owner/hostname (e.g., "f4d_test")
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value (document ID)
        updates: Dictionary of fields to update. Can include:
            - exp_name: Experiment name
            - exp_location: Experiment location
            - label: Sensor label(s) as list of strings (legacy single string is coerced)
            - location: Sensor location
            - coordinates: Dict with x, y, z keys
            - Any other fields from the sensor document
    
    Returns:
        dict: Operation result with keys:
            - success (bool): True if operation succeeded
            - status (str): "updated" or "error"
            - message (str): Human-readable message
            - error/owner/mac_address/updated_llas/failed_llas: Included when a
              missing LLA is classified as LLA_MISMATCH for a known owner/MAC
    """
    operation_start = time.time()
    logger.info(
        f"[UPDATE_SENSOR_METADATA] Starting operation | "
        f"Hostname: {hostname} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla} | "
        f"Updates: {list(updates.keys())}"
    )
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Get document reference: sensors/{LLA}
        doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
        
        # Check if document exists
        doc = await doc_ref.get()
        
        if not doc.exists:
            if hostname and mac_address and await _owner_mac_has_registered_sensors(
                db,
                hostname,
                mac_address
            ):
                total_duration = time.time() - operation_start
                logger.warning(
                    f"[UPDATE_SENSOR_METADATA] LLA mismatch | "
                    f"Owner: {hostname} | "
                    f"MAC: {mac_address} | "
                    f"LLA: {lla} | "
                    f"Duration: {total_duration:.3f}s"
                )
                return _build_lla_mismatch_result(
                    owner=hostname,
                    mac_address=mac_address,
                    updated_llas=[],
                    failed_llas=[lla]
                )

            # Document does not exist and owner/MAC do not resolve to a known group.
            total_duration = time.time() - operation_start
            logger.warning(
                f"[UPDATE_SENSOR_METADATA] Document not found | "
                f"LLA: {lla} | "
                f"Duration: {total_duration:.3f}s"
            )
            
            return {
                "success": False,
                "status": "error",
                "message": f"Sensor with LLA '{lla}' not found."
            }
        
        # Validate owner and mac only when experiment is active (active_exp True)
        doc_data = doc.to_dict()
        doc_owner = doc_data.get("owner", "")
        doc_mac = doc_data.get("mac", "")
        doc_active_exp = doc_data.get("active_exp", False)
        is_active_exp = doc_active_exp is True or (
            isinstance(doc_active_exp, str) and str(doc_active_exp).lower() == "true"
        )
        
        if is_active_exp:
            if hostname and doc_owner != hostname:
                total_duration = time.time() - operation_start
                logger.warning(
                    f"[UPDATE_SENSOR_METADATA] Owner mismatch | "
                    f"Expected: {hostname}, Found: {doc_owner} | "
                    f"Duration: {total_duration:.3f}s"
                )
                return {
                    "success": False,
                    "status": "error",
                    "message": f"Owner mismatch: expected '{hostname}', found '{doc_owner}'"
                }
            
            if mac_address and doc_mac != mac_address:
                total_duration = time.time() - operation_start
                logger.warning(
                    f"[UPDATE_SENSOR_METADATA] MAC mismatch | "
                    f"Expected: {mac_address}, Found: {doc_mac} | "
                    f"Duration: {total_duration:.3f}s"
                )
                return {
                    "success": False,
                    "status": "error",
                    "message": f"MAC address mismatch: expected '{mac_address}', found '{doc_mac}'"
                }
        
        # Prepare update dictionary
        firestore_updates = {
            "updated_at": SERVER_TIMESTAMP,
        }
        if not is_active_exp:
            if hostname:
                firestore_updates["owner"] = hostname
            if mac_address:
                firestore_updates["mac"] = mac_address

        # Map frontend field names to Firestore field names
        field_mapping = {
            "exp_name": "exp_name",
            "exp_location": "exp_location",
            "label": "label",
            "location": "location",
            "coordinates": "coordinates",
            "label_options": "label_options",
            "rfid": "rfid",
            "frequency": "frequency",
            "is_active": "is_active",
            "is_valid": "is_valid",
            "active_exp": "active_exp",
            "exp_id": "exp_id",
            # Add any other fields as needed
        }
        
        # Process updates
        for key, value in updates.items():
            if key in field_mapping:
                firestore_key = field_mapping[key]
                
                # Special handling for coordinates
                if key == "coordinates" and isinstance(value, dict):
                    # Ensure coordinates is a proper dict with x, y, z (all keys present, even if None)
                    firestore_updates[firestore_key] = {
                        "x": value.get("x") if "x" in value else None,
                        "y": value.get("y") if "y" in value else None,
                        "z": value.get("z") if "z" in value else None
                    }
                elif key == "label":
                    firestore_updates[firestore_key] = _normalize_label_for_write(value)
                else:
                    # Direct field update
                    firestore_updates[firestore_key] = value
            else:
                # Allow direct field updates if key doesn't match mapping
                # This provides flexibility for future fields
                logger.debug(
                    f"[UPDATE_SENSOR_METADATA] Direct field update | "
                    f"Key: {key} (not in mapping)"
                )
                firestore_updates[key] = value
        
        # Perform update
        await doc_ref.update(firestore_updates)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[UPDATE_SENSOR_METADATA] Document updated | "
            f"LLA: {lla} | "
            f"Fields updated: {list(firestore_updates.keys())} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        return {
            "success": True,
            "status": "updated",
            "message": f"Successfully updated sensor metadata for {lla}",
            "updated_fields": list(firestore_updates.keys())
        }
    
    except Exception as e:
        error_msg = f"Firestore error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[UPDATE_SENSOR_METADATA] Error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "success": False,
            "status": "error",
            "message": error_msg
        }


async def batch_update_sensor_metadata(
    sensors_updates: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Batch update metadata for multiple sensors in Firestore.
    This efficiently updates multiple sensors in a single batch operation (up to 500).
    
    Args:
        sensors_updates: List of update dictionaries, each containing:
            - lla (str): LLA value (document ID)
            - hostname (str, optional): Owner/hostname for validation
            - mac_address (str, optional): MAC address for validation
            - updates (dict): Dictionary of fields to update
    
    Returns:
        dict: Operation result with keys:
            - success (bool): True if all operations succeeded
            - status (str): "updated" or "error"
            - message (str): Human-readable message
            - updated_llas (list): List of successfully updated LLAs
            - failed_llas (dict or list): Generic failure details, or the
              submitted missing LLAs for a structured LLA_MISMATCH result
            - total_operations (int): Total number of operations attempted
    """
    operation_start = time.time()
    logger.info(
        f"[BATCH_UPDATE_SENSOR_METADATA] Starting batch operation | "
        f"Sensors: {len(sensors_updates)}"
    )
    
    updated_llas = []
    failed_llas = {}
    missing_lla_candidates = []
    request_groups = []
    total_operations = 0
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Create batch writer
        batch_writer = FirestoreBatchWriter(db)
        
        # Process each sensor update
        for sensor_update in sensors_updates:
            lla = sensor_update.get("lla")
            if not lla:
                failed_llas[lla or "unknown"] = "Missing LLA field"
                continue
            
            hostname = sensor_update.get("owner") or sensor_update.get("hostname") or ""
            mac_address = sensor_update.get("mac_address")
            updates = sensor_update.get("updates", {})

            if hostname and mac_address:
                owner_mac_pair = (hostname, mac_address)
                if owner_mac_pair not in request_groups:
                    request_groups.append(owner_mac_pair)
            
            if not updates:
                failed_llas[lla] = "Empty updates dictionary"
                continue
            
            try:
                # Get document reference
                doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
                
                # Check if document exists
                doc = await doc_ref.get()
                
                if not doc.exists:
                    failed_llas[lla] = "Sensor not found"
                    missing_lla_candidates.append((lla, hostname, mac_address))
                    continue
                
                # Validate owner and mac only when experiment is active (active_exp True)
                doc_data = doc.to_dict()
                doc_owner = doc_data.get("owner", "")
                doc_mac = doc_data.get("mac", "")
                doc_active_exp = doc_data.get("active_exp", False)
                is_active_exp = doc_active_exp is True or (
                    isinstance(doc_active_exp, str) and str(doc_active_exp).lower() == "true"
                )
                
                if is_active_exp:
                    if hostname and doc_owner != hostname:
                        failed_llas[lla] = f"Owner mismatch: expected '{hostname}', found '{doc_owner}'"
                        continue
                    
                    if mac_address and doc_mac != mac_address:
                        failed_llas[lla] = f"MAC mismatch: expected '{mac_address}', found '{doc_mac}'"
                        continue
                
                # Prepare update dictionary
                firestore_updates = {
                    "updated_at": SERVER_TIMESTAMP
                }
                if not is_active_exp:
                    if hostname:
                        firestore_updates["owner"] = hostname
                    if mac_address:
                        firestore_updates["mac"] = mac_address

                # Map frontend field names to Firestore field names
                field_mapping = {
                    "exp_name": "exp_name",
                    "exp_location": "exp_location",
                    "label": "label",
                    "location": "location",
                    "coordinates": "coordinates",
                    "label_options": "label_options",
                    "rfid": "rfid",
                    "frequency": "frequency",
                    "is_active": "is_active",
                    "is_valid": "is_valid",
                    "active_exp": "active_exp",
                    "exp_id": "exp_id",
                }
                
                # Process updates
                for key, value in updates.items():
                    if key in field_mapping:
                        firestore_key = field_mapping[key]
                        
                        # Special handling for coordinates
                        if key == "coordinates" and isinstance(value, dict):
                            firestore_updates[firestore_key] = {
                                "x": value.get("x") if "x" in value else None,
                                "y": value.get("y") if "y" in value else None,
                                "z": value.get("z") if "z" in value else None
                            }
                        elif key == "label":
                            firestore_updates[firestore_key] = _normalize_label_for_write(value)
                        else:
                            firestore_updates[firestore_key] = value
                    else:
                        # Allow direct field updates
                        firestore_updates[key] = value
                
                # Add to batch
                batch_writer.add_update(doc_ref, firestore_updates)
                total_operations += 1
                
            except Exception as e:
                failed_llas[lla] = f"Error processing update: {str(e)}"
                logger.warning(
                    f"[BATCH_UPDATE_SENSOR_METADATA] Failed to process sensor {lla} | "
                    f"Error: {str(e)}"
                )

        # Commit batch if there are operations
        if total_operations > 0:
            await batch_writer.commit()
            # Get list of successfully updated LLAs
            updated_llas = [
                su.get("lla") for su in sensors_updates 
                if su.get("lla") and su.get("lla") not in failed_llas
            ]
            logger.info(
                f"[BATCH_UPDATE_SENSOR_METADATA] Batch committed | "
                f"Updated: {len(updated_llas)} | "
                f"Failed: {len(failed_llas)} | "
                f"Operations: {total_operations}"
            )
        else:
            logger.warning(
                f"[BATCH_UPDATE_SENSOR_METADATA] No valid operations to commit | "
                f"All sensors failed validation"
            )

        # Missing-LLA classification is optional diagnostic enrichment. Run it
        # only after valid operations have committed, and only when every
        # missing row independently supplied the same complete owner/MAC pair.
        lla_mismatch_llas = []
        mismatch_owner = ""
        mismatch_mac_address = ""
        if missing_lla_candidates and len(request_groups) == 1:
            mismatch_owner, mismatch_mac_address = request_groups[0]
            group_missing_llas = [
                candidate_lla
                for candidate_lla, candidate_owner, candidate_mac in missing_lla_candidates
                if candidate_owner
                and candidate_mac
                and (candidate_owner, candidate_mac)
                == (mismatch_owner, mismatch_mac_address)
            ]

            if len(group_missing_llas) == len(missing_lla_candidates):
                try:
                    if await _owner_mac_has_registered_sensors(
                        db,
                        mismatch_owner,
                        mismatch_mac_address
                    ):
                        lla_mismatch_llas = _ordered_unique(group_missing_llas)
                        logger.warning(
                            f"[BATCH_UPDATE_SENSOR_METADATA] LLA mismatch detected | "
                            f"Owner: {mismatch_owner} | "
                            f"MAC: {mismatch_mac_address} | "
                            f"Failed: {len(lla_mismatch_llas)}"
                        )
                except Exception as classification_error:
                    logger.error(
                        f"[BATCH_UPDATE_SENSOR_METADATA] LLA mismatch classification failed; "
                        f"preserving generic missing-sensor failures | "
                        f"Owner: {mismatch_owner} | "
                        f"MAC: {mismatch_mac_address} | "
                        f"Committed: {len(updated_llas)} | "
                        f"Error: {str(classification_error)}",
                        exc_info=True
                    )
        
        total_duration = time.time() - operation_start
        success = len(failed_llas) == 0 and len(updated_llas) > 0
        
        logger.info(
            f"[BATCH_UPDATE_SENSOR_METADATA] Batch operation completed | "
            f"Updated: {len(updated_llas)} | "
            f"Failed: {len(failed_llas)} | "
            f"Duration: {total_duration:.3f}s"
        )

        if lla_mismatch_llas and all(
            failed_lla in lla_mismatch_llas for failed_lla in failed_llas
        ):
            return _build_lla_mismatch_result(
                owner=mismatch_owner,
                mac_address=mismatch_mac_address,
                updated_llas=updated_llas,
                failed_llas=lla_mismatch_llas,
                total_operations=total_operations
            )
        
        return {
            "success": success,
            "status": "updated" if success else "error",
            "message": f"Updated {len(updated_llas)} sensor(s), {len(failed_llas)} failed" if failed_llas else f"Successfully updated {len(updated_llas)} sensor(s)",
            "updated_llas": updated_llas,
            "failed_llas": failed_llas if failed_llas else None,
            "total_operations": total_operations
        }
    
    except Exception as e:
        error_msg = f"Batch operation error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[BATCH_UPDATE_SENSOR_METADATA] Error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "success": False,
            "status": "error",
            "message": error_msg,
            "updated_llas": updated_llas,
            "failed_llas": failed_llas if failed_llas else None,
            "total_operations": total_operations
        }


async def update_sensor_last_package(
    sensors_data: Dict[str, Dict[str, Any]],
    hostname: Optional[str] = None,
    mac_address: Optional[str] = None,
    time_zone: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Update the last_package field for one or more sensors in Firestore.
    This efficiently updates sensors using batch operations (up to 500 per batch).
    Works for both single sensor (dict with 1 key) and multiple sensors.

    If hostname and mac_address are provided, missing sensors will be automatically
    registered with Last_Package data included in the same batch operation.

    active_exp behavior (for existing sensors):
    - When active_exp is True: Validate owner/mac match if hostname and mac_address
      are provided; add to failed_llas on mismatch.
    - When active_exp is False: Include owner and mac in the update when hostname
      and mac_address are provided.

    Args:
        sensors_data: Dictionary mapping LLA to package_data dictionaries.
                     Example (single): {"lla1": {"temp": 25.0}}
                     Example (multiple): {"lla1": {"temp": 25.0}, "lla2": {"temp": 26.0}}
        hostname: Optional hostname/owner for auto-registration of missing sensors.
        mac_address: Optional MAC address for auto-registration of missing sensors.
    
    Returns:
        dict: Operation result with keys:
            - success (bool): True if all operations succeeded
            - status (str): "updated" or "error"
            - message (str): Human-readable message
            - updated_llas (list): List of successfully updated LLAs (existing sensors)
            - registered_llas (list): List of successfully registered LLAs (new sensors)
            - failed_llas (dict): Dictionary of failed LLAs with error messages
            - total_operations (int): Total number of operations attempted
    """
    operation_start = time.time()
    logger.debug(
        f"[UPDATE_SENSOR_LAST_PACKAGE] Starting operation | "
        f"Sensors: {len(sensors_data)} | "
        f"Auto-register: {hostname is not None and mac_address is not None}"
    )
    
    updated_llas = []
    registered_llas = []
    failed_llas = {}
    total_operations = 0
    
    try:
        # Get Firestore client
        db = await get_client()
        
        # Create batch writer
        batch_writer = FirestoreBatchWriter(db)
        
        # First, verify all documents exist and prepare batch operations
        doc_refs = {}
        for lla in sensors_data.keys():
            doc_ref = db.collection(SENSORS_COLLECTION).document(lla)
            doc_refs[lla] = doc_ref
        
        # Check which documents exist (can batch these queries too)
        # But for now, let's check them individually to handle missing docs gracefully
        existing_llas = []
        existing_docs = {}  # lla -> doc
        missing_llas = []
        
        for lla, doc_ref in doc_refs.items():
            try:
                doc = await doc_ref.get()
                if doc.exists:
                    existing_llas.append(lla)
                    existing_docs[lla] = doc
                else:
                    missing_llas.append(lla)
            except Exception as e:
                missing_llas.append(lla)
                failed_llas[lla] = f"Error checking document: {str(e)}"
        
        # Add update operations for existing documents to batch
        for lla in existing_llas:
            package_data = sensors_data[lla]
            doc_ref = doc_refs[lla]
            doc = existing_docs[lla]
            doc_data = doc.to_dict()
            doc_owner = doc_data.get("owner", "")
            doc_mac = doc_data.get("mac", "")
            doc_active_exp = doc_data.get("active_exp", False)
            is_active_exp = doc_active_exp is True or (
                isinstance(doc_active_exp, str)
                and str(doc_active_exp).lower() == "true"
            )

            # Validate owner/mac when experiment is active
            if is_active_exp and hostname and mac_address:
                if doc_owner != hostname:
                    failed_llas[lla] = f"Owner mismatch: expected '{hostname}', found '{doc_owner}'"
                    continue
                if doc_mac != mac_address:
                    failed_llas[lla] = f"MAC mismatch: expected '{mac_address}', found '{doc_mac}'"
                    continue

            update_data = {
                "last_package": package_data,
                "last_seen": SERVER_TIMESTAMP,
                "updated_at": SERVER_TIMESTAMP,
                "time_zone": time_zone if time_zone else {},
            }
            if not is_active_exp:
                if hostname:
                    update_data["owner"] = hostname
                if mac_address:
                    update_data["mac"] = mac_address

            batch_writer.add_update(doc_ref, update_data)
            updated_llas.append(lla)  # Track which sensors are being updated
            total_operations += 1
        
        # Auto-register missing sensors if hostname and mac_address are provided
        if missing_llas and hostname and mac_address:
            for lla in missing_llas:
                # Skip if already in failed_llas (error during check)
                if lla in failed_llas:
                    continue
                
                try:
                    package_data = sensors_data[lla]
                    doc_ref = doc_refs[lla]
                    
                    # Create base document with Last_Package data included
                    base_doc = _create_base_sensor_document(hostname, mac_address, lla)
                    base_doc["last_package"] = package_data  # Include Last_Package data
                    base_doc["last_seen"] = SERVER_TIMESTAMP
                    
                    # Use SET operation to create new document
                    batch_writer.add_set(doc_ref, base_doc)
                    registered_llas.append(lla)
                    total_operations += 1
                    
                    logger.debug(
                        f"[UPDATE_SENSOR_LAST_PACKAGE] Auto-registering sensor | "
                        f"LLA: {lla} | "
                        f"Hostname: {hostname} | "
                        f"MAC: {mac_address}"
                    )
                except Exception as e:
                    failed_llas[lla] = f"Error preparing registration: {str(e)}"
                    logger.warning(
                        f"[UPDATE_SENSOR_LAST_PACKAGE] Failed to prepare registration | "
                        f"LLA: {lla} | "
                        f"Error: {str(e)}"
                    )
        elif missing_llas:
            # Missing sensors but no hostname/mac_address provided
            for lla in missing_llas:
                if lla not in failed_llas:
                    failed_llas[lla] = "Sensor not found (hostname/mac_address required for auto-registration)"
                    logger.warning(
                        f"[UPDATE_SENSOR_LAST_PACKAGE] Cannot auto-register sensor | "
                        f"LLA: {lla} | "
                        f"Reason: Missing hostname or mac_address"
                    )
        
        # Commit batch if there are operations
        if total_operations > 0:
            await batch_writer.commit()
            # Combine updated and registered LLAs for total count
            all_processed_llas = updated_llas + registered_llas
            logger.debug(
                f"[UPDATE_SENSOR_LAST_PACKAGE] Batch committed | "
                f"Updated: {len(updated_llas)} | "
                f"Registered: {len(registered_llas)} | "
                f"Failed: {len(failed_llas)} | "
                f"Operations: {total_operations}"
            )
        else:
            logger.warning(
                f"[UPDATE_SENSOR_LAST_PACKAGE] No valid operations to commit | "
                f"All sensors failed validation"
            )
        
        total_duration = time.time() - operation_start
        all_processed_llas = updated_llas + registered_llas
        success = len(failed_llas) == 0 and len(all_processed_llas) > 0
        
        # Build message
        message_parts = []
        if len(updated_llas) > 0:
            message_parts.append(f"updated {len(updated_llas)} sensor(s)")
        if len(registered_llas) > 0:
            message_parts.append(f"registered {len(registered_llas)} sensor(s)")
        if len(failed_llas) > 0:
            message_parts.append(f"{len(failed_llas)} failed")
        
        message = ", ".join(message_parts) if message_parts else "No operations performed"
        
        logger.debug(
            f"[UPDATE_SENSOR_LAST_PACKAGE] Operation completed | "
            f"Updated: {len(updated_llas)} | "
            f"Registered: {len(registered_llas)} | "
            f"Failed: {len(failed_llas)} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        return {
            "success": success,
            "status": "updated" if success else "error",
            "message": message,
            "updated_llas": updated_llas,
            "registered_llas": registered_llas if registered_llas else None,
            "failed_llas": failed_llas if failed_llas else None,
            "total_operations": total_operations
        }
    
    except Exception as e:
        error_msg = f"Operation error: {str(e)}"
        total_duration = time.time() - operation_start
        logger.error(
            f"[UPDATE_SENSOR_LAST_PACKAGE] Error | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        return {
            "success": False,
            "status": "error",
            "message": error_msg,
            "updated_llas": updated_llas,
            "registered_llas": registered_llas if registered_llas else None,
            "failed_llas": failed_llas if failed_llas else None,
            "total_operations": total_operations
        }
