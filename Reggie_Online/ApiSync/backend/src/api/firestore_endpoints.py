"""
Firestore GET endpoints for querying sensor metadata.
Provides API responses for Firestore metadata queries.
"""
from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints
from typing import Annotated, Any, Optional, List, Literal
from datetime import datetime
from google.cloud.exceptions import NotFound
import logging
import time

from .firestore_repository import get_sensor_metadata, get_sensor_metadata_canonical, get_sensor_metadata_by_lla, get_all_sensors_metadata, get_all_sensors_metadata_canonical, get_last_package_metadata, get_last_package_metadata_canonical, get_experiment_names, get_experiment_names_canonical, register_sensor, update_sensor_last_seen, delete_sensor, update_sensor_metadata, batch_update_sensor_metadata
from .firestore_repository import device_heartbeat, set_device_stream, get_device, DeviceOwnerMismatchError
from .permissions_service import (
    PermissionsNotFoundError,
    PermissionsResponseFormatError,
    PermissionsServiceError,
    resolve_permissions_by_email,
)

# Set up logger
logger = logging.getLogger(__name__)

router = APIRouter()


DeviceIdentityText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
DeviceMacAddress = Annotated[
    str, StringConstraints(
        min_length=12, max_length=12, pattern=r"^[0-9a-fA-F]{12}$", to_lower=True
    )
]


class DeviceControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: DeviceIdentityText = Field(examples=["dynamic_stream_test_owner"])
    mac_address: DeviceMacAddress = Field(examples=["deadbeef0001"])


class DeviceHeartbeatRequest(DeviceControlRequest):
    hostname: DeviceIdentityText = Field(examples=["f4d_dynamic_stream_test_pi"])
    health: Optional[dict[str, Any]] = Field(
        default=None, description="Optional health fields, merged under health only."
    )


class DeviceStreamRequest(DeviceControlRequest):
    duration_seconds: StrictInt = Field(
        ge=0, le=86400,
        description="Lease length in seconds, up to 24 hours. Zero closes the lease.",
        examples=[900],
    )


class DeviceStreamState(BaseModel):
    active: bool
    open_until: Optional[datetime]
    remaining_seconds: int = Field(ge=0)


class DeviceControlResponse(BaseModel):
    success: bool
    owner: str
    mac_address: str
    stream: DeviceStreamState


@router.get("/GCP-FS/device", tags=["devices"])
async def device_read_endpoint(
    owner: DeviceIdentityText,
    mac_address: DeviceMacAddress,
    full: Literal["true", "false"] = Query(
        "false", description="Only full=true returns the complete stored device document."
    ),
):
    """Read device presence; last_seen uses health.time_zone with DST rules.

    last_seen is YYYY-MM-DDTHH:MM:SS in the device timezone (UTC if absent),
    with fractional seconds and timezone suffix omitted, without rounding.
    """
    try:
        result = await get_device(owner, mac_address, full=full == "true")
        # Preserve precision for any other stored timestamps in full mode.
        return jsonable_encoder(result, custom_encoder={
            DatetimeWithNanoseconds: lambda value: value.rfc3339(),
        })
    except NotFound:
        raise HTTPException(status_code=404, detail=f"Device not found: {mac_address}")
    except DeviceOwnerMismatchError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("[DEVICE_READ] Firestore read failed")
        raise HTTPException(status_code=500, detail="Device read failed")


@router.post("/FS/device/heartbeat", response_model=DeviceControlResponse, tags=["devices"])
async def device_heartbeat_endpoint(request: DeviceHeartbeatRequest):
    """Upsert device presence and return the current lease without changing it."""
    try:
        return await device_heartbeat(
            request.owner, request.mac_address, request.hostname, request.health
        )
    except Exception:
        logger.exception("[DEVICE_HEARTBEAT] Firestore operation failed")
        raise HTTPException(status_code=500, detail="Device heartbeat failed")


@router.post("/FS/device/stream", response_model=DeviceControlResponse, tags=["devices"])
async def device_stream_endpoint(request: DeviceStreamRequest):
    """Open/replace or close a device lease using server-generated UTC expiry."""
    try:
        return await set_device_stream(
            request.owner, request.mac_address, request.duration_seconds
        )
    except Exception:
        logger.exception("[DEVICE_STREAM] Firestore operation failed")
        raise HTTPException(status_code=500, detail="Device stream update failed")


LEGACY_SENSOR_RESPONSE_EXAMPLE = {
    "success": True,
    "project": "project-id",
    "dataset": "owner-1",
    "table": "mac-1_metadata",
    "full_table": "project-id.owner-1.mac-1_metadata",
    "count": 1,
    "data": [
        {
            "LLA": "sensor-1",
            "Owner": "owner-1",
            "Mac_Address": "mac-1",
            "Coordinates_X": 0,
            "Coordinates_Y": 0,
            "Coordinates_Z": 0,
            "Last_Package": {},
        }
    ],
}

FIRESTORE_SENSOR_RESPONSE_EXAMPLE = {
    "success": True,
    "project": "project-id",
    "dataset": "owner-1",
    "table": "mac-1_metadata",
    "full_table": "project-id.owner-1.mac-1_metadata",
    "count": 1,
    "data": [
        {
            "lla": "sensor-1",
            "owner": "owner-1",
            "mac": "mac-1",
            "coordinates": {
                "x": None,
                "y": 0,
                "z": 1.5,
            },
            "alerts": {
                "alerted": False,
                "battery_percentage": None,
                "email_sent": False,
            },
            "last_package": {},
        }
    ],
}

LAST_PACKAGE_RESPONSE_EXAMPLE = {
    "success": True,
    "project": "project-id",
    "dataset": "owner-1",
    "table": "mac-1_metadata",
    "full_table": "project-id.owner-1.mac-1_metadata",
    "count": 1,
    "data": [
        {
            "LLA": "sensor-1",
            "Owner": "owner-1",
            "Mac_Address": "mac-1",
            "Last_Package": {
                "package_number": 1,
            },
        }
    ],
}

LAST_PACKAGE_V2_RESPONSE_EXAMPLE = {
    "success": True,
    "project": "project-id",
    "dataset": "owner-1",
    "table": "mac-1_metadata",
    "full_table": "project-id.owner-1.mac-1_metadata",
    "count": 1,
    "data": [
        {
            "lla": "sensor-1",
            "owner": "owner-1",
            "mac": "mac-1",
            "coordinates": {
                "x": None,
                "y": 0,
                "z": 1.5,
            },
            "alerts": {
                "alerted": False,
                "battery_percentage": None,
                "email_sent": False,
            },
            "last_package": {
                "package_number": 1,
            },
        }
    ],
}

EXPERIMENT_SUMMARIES_RESPONSE_EXAMPLE = {
    "success": True,
    "project": "project-id",
    "dataset": "owner-1",
    "table": "mac-1_metadata",
    "count": 1,
    "experiments": [
        {
            "exp_name": "experiment-1",
            "exp_status": None,
            "exp_started_at": None,
            "total_sensors": 1,
            "active_count": 1,
            "replaced_count": 0,
        }
    ],
}


class SensorRegisterRequest(BaseModel):
    """Request model for sensor registration endpoint."""
    hostname: str
    mac_address: str
    lla: str


class SensorUpdateRequest(BaseModel):
    """Request model for sensor update endpoint."""
    hostname: str
    mac_address: str
    lla: str


class SensorMetadataUpdateRequest(BaseModel):
    """Request model for sensor metadata update endpoint.

    Supports both single and batch formats:
    - Single: {"owner": "...", "mac_address": "...", "lla": "...", "updates": {...}}
    - Batch: {"sensors": [{"lla": "...", "owner": "...", "mac_address": "...", "updates": {...}}, ...]}

    New clients, including Reggie, should use 'owner'. The legacy 'hostname'
    key remains accepted as a backward-compatible alias. If both are supplied,
    'owner' takes precedence. Fields inside 'updates' use lowercase/canonical
    Firestore metadata names. When 'coordinates' are supplied, clients should
    provide x, y, and z. There is no V2 metadata write endpoint.
    """
    owner: Optional[str] = None
    hostname: Optional[str] = None  # Deprecated: use 'owner' instead
    mac_address: Optional[str] = None
    lla: Optional[str] = None
    updates: Optional[dict] = None
    sensors: Optional[List[dict]] = None  # For batch updates


class DeviceResolveInfo(BaseModel):
    """Per-MAC enrichment from F4D_mac_to_device (additive API field)."""
    mac_address: str
    device_name: Optional[str] = None
    description: Optional[str] = None
    ip_addresses: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    source: Optional[str] = None


class OwnerMacGroup(BaseModel):
    """Model for owner with MAC addresses."""
    owner: str
    mac_addresses: List[str]
    devices: List[DeviceResolveInfo]


class PermissionsResolveResponse(BaseModel):
    """Response model for permissions resolve endpoint."""
    success: bool
    email: str
    owners: List[OwnerMacGroup]


async def query_active_metadata(
    mac_address: str,
    lla: str,
    owner: Optional[str] = None,
    hostname: Optional[str] = None
):
    """
    Query Firestore for sensor metadata by LLA.
    
    Uses /GCP-FS/ prefix for Firestore endpoints.
    
    Args:
        owner: Owner identifier (e.g., "Icore_Pi", "f4d_test") - preferred parameter
        hostname: Owner/hostname (e.g., "f4d_test") - backward compatibility alias for owner
        mac_address: MAC address (e.g., "aaaaaaaaaaaa")
        lla: LLA value (required) - Firestore document ID
    
    Returns:
        dict: Query results with metadata in JSON format:
            - success (bool): True if successful
            - project (str): GCP project ID
            - dataset (str): hostname (for compatibility)
            - table (str): {mac_address}_metadata (for compatibility)
            - full_table (str): Full table identifier (for compatibility)
            - count (int): Number of records (always 1 for single LLA)
            - data (list): List of metadata records
    
    Raises:
        HTTPException 422: If neither owner nor hostname is provided
        HTTPException 404: If sensor document not found
        HTTPException 400: If owner or MAC address doesn't match
        HTTPException 500: If Firestore error occurs
    
    Example:
        GET /GCP-FS/metadata/active?owner=Icore_Pi&mac_address=2ccf6730ab5f&lla=fd002124b00ccf7399b
        GET /GCP-FS/metadata/active?hostname=f4d_test&mac_address=aaaaaaaaaaaa&lla=fd002124b00ccf7399b
    """
    # Use owner if provided, otherwise fall back to hostname
    hostname_value = owner if owner is not None else hostname
    
    if hostname_value is None:
        raise HTTPException(
            status_code=422,
            detail="Either 'owner' or 'hostname' parameter is required"
        )
    logger.info(f"[ENDPOINT] GET /GCP-FS/metadata/active | Hostname: {hostname_value} | MAC: {mac_address} | LLA: {lla}")
    operation_start = time.time()
    logger.info(
        f"[QUERY_ACTIVE_METADATA] Starting query | "
        f"Hostname: {hostname_value} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )
    
    try:
        # Get metadata from Firestore
        result = await get_sensor_metadata(hostname_value, mac_address, lla)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[QUERY_ACTIVE_METADATA] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )
        
        return result
    
    except NotFound as e:
        error_msg = f"Metadata not found for LLA: {lla}"
        total_duration = time.time() - operation_start
        logger.warning(
            f"[QUERY_ACTIVE_METADATA] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise HTTPException(status_code=404, detail=error_msg)
    
    except ValueError as e:
        # Owner or MAC mismatch
        error_msg = str(e)
        total_duration = time.time() - operation_start
        logger.warning(
            f"[QUERY_ACTIVE_METADATA] Validation failed | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise HTTPException(status_code=400, detail=error_msg)
    
    except Exception as e:
        # Get more detailed error information
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"
        
        error_msg = (
            f"Error querying metadata: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[QUERY_ACTIVE_METADATA] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


async def query_active_metadata_v2(
    owner: str,
    mac_address: str,
    lla: str
):
    """
    Query one sensor while preserving its canonical Firestore structure.

    Status handling and the outer response wrapper match the legacy active
    metadata endpoint. Unlike the legacy endpoint, V2 requires `owner`
    explicitly and does not accept the legacy `hostname` alias; FastAPI
    returns a 422 automatically if `owner` is omitted.
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/v2/metadata/active | Owner: {owner} | MAC: {mac_address} | LLA: {lla}")
    operation_start = time.time()
    logger.info(
        f"[QUERY_ACTIVE_METADATA_V2] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"LLA: {lla}"
    )

    try:
        result = await get_sensor_metadata_canonical(owner, mac_address, lla)

        total_duration = time.time() - operation_start
        logger.info(
            f"[QUERY_ACTIVE_METADATA_V2] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )

        return result

    except NotFound:
        error_msg = f"Metadata not found for LLA: {lla}"
        total_duration = time.time() - operation_start
        logger.warning(
            f"[QUERY_ACTIVE_METADATA_V2] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise HTTPException(status_code=404, detail=error_msg)

    except ValueError as e:
        error_msg = str(e)
        total_duration = time.time() - operation_start
        logger.warning(
            f"[QUERY_ACTIVE_METADATA_V2] Validation failed | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise HTTPException(status_code=400, detail=error_msg)

    except Exception as e:
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"

        error_msg = (
            f"Error querying metadata: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[QUERY_ACTIVE_METADATA_V2] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get("/phone-app/NFC/fetch-data", tags=["phone-app"])
async def query_phone_app_metadata(lla: str):
    """
    Query Firestore metadata by LLA for phone-app NFC clients.

    Args:
        lla: LLA value (required) - Firestore document ID

    Returns:
        dict: Query results with metadata in JSON format:
            - success (bool): True if successful
            - project (str): GCP project ID
            - dataset (str): owner (for compatibility)
            - table (str): {mac_address}_metadata (for compatibility)
            - full_table (str): Full table identifier (for compatibility)
            - count (int): Number of records (always 1 for single LLA)
            - data (list): List of metadata records
    """
    logger.info(f"[ENDPOINT] GET /phone-app/NFC/fetch-data | LLA: {lla}")
    operation_start = time.time()
    logger.info(f"[QUERY_PHONE_APP_METADATA] Starting query | LLA: {lla}")

    try:
        result = await get_sensor_metadata_by_lla(lla)
        # Phone app response should not expose full_table.
        result.pop("full_table", None)

        total_duration = time.time() - operation_start
        logger.info(
            f"[QUERY_PHONE_APP_METADATA] Query completed | "
            f"Count: {result['count']} | "
            f"Duration: {total_duration:.3f}s"
        )
        return result

    except NotFound:
        total_duration = time.time() - operation_start
        logger.warning(
            f"[QUERY_PHONE_APP_METADATA] Document not found | "
            f"LLA: {lla} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise HTTPException(status_code=404, detail=f"Metadata not found for LLA: {lla}")

    except Exception as e:
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"
        total_duration = time.time() - operation_start
        logger.error(
            f"[QUERY_PHONE_APP_METADATA] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(
            status_code=500,
            detail=f"Error querying metadata: {error_str} (Type: {error_type})"
        )


@router.post("/FS/sensor/register", tags=["sensors"])
async def register_sensor_endpoint(request: SensorRegisterRequest):
    """
    Register a new sensor in Firestore.
    
    Behavior:
    - If document EXISTS: Return error (sensor already registered)
    - If document MISSING: Create new document with base schema
    
    Args:
        request: SensorRegisterRequest with hostname, mac_address, and lla
    
    Returns:
        dict: Operation result:
            - success (bool): True if operation succeeded
            - status (str): "created" or "error"
            - message (str): Human-readable message
    
    Example:
        POST /FS/sensor/register
        {
            "hostname": "f4d_test",
            "mac_address": "aaaaaaaaaaaa",
            "lla": "fd002124b00ccf7399b"
        }
    """
    logger.info(f"[ENDPOINT] POST /FS/sensor/register | Hostname: {request.hostname} | MAC: {request.mac_address} | LLA: {request.lla}")
    operation_start = time.time()
    logger.info(
        f"[REGISTER_SENSOR_ENDPOINT] Request received | "
        f"Hostname: {request.hostname} | "
        f"MAC: {request.mac_address} | "
        f"LLA: {request.lla}"
    )
    
    try:
        # Call repository function
        result = await register_sensor(
            hostname=request.hostname,
            mac_address=request.mac_address,
            lla=request.lla
        )
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[REGISTER_SENSOR_ENDPOINT] Operation completed | "
            f"Status: {result['status']} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        # Return appropriate HTTP status based on result
        if not result.get("success", False):
            raise HTTPException(status_code=400, detail=result.get("message", "Registration failed"))
        
        return result
    
    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e) if str(e) else "No error message available"
        
        error_msg = (
            f"Error processing request: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[REGISTER_SENSOR_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_str} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.post("/FS/sensor/update", tags=["sensors"])
async def update_sensor_endpoint(request: SensorUpdateRequest):
    """
    Update existing sensor's last_seen timestamp.
    
    Behavior:
    - If document EXISTS: Update only `last_seen` and `updated_at` with SERVER_TIMESTAMP
    - If document MISSING: Return error (sensor not found)
    
    Note: This endpoint currently only updates last_seen. More update capabilities
    will be added later to update other fields in the base_sensor_document.
    
    Args:
        request: SensorUpdateRequest with hostname, mac_address, and lla
    
    Returns:
        dict: Operation result:
            - success (bool): True if operation succeeded
            - status (str): "updated" or "error"
            - message (str): Human-readable message
    
    Example:
        POST /FS/sensor/update
        {
            "hostname": "f4d_test",
            "mac_address": "aaaaaaaaaaaa",
            "lla": "fd002124b00ccf7399b"
        }
    """
    logger.info(f"[ENDPOINT] POST /FS/sensor/update | Hostname: {request.hostname} | MAC: {request.mac_address} | LLA: {request.lla}")
    operation_start = time.time()
    logger.info(
        f"[UPDATE_SENSOR_ENDPOINT] Request received | "
        f"Hostname: {request.hostname} | "
        f"MAC: {request.mac_address} | "
        f"LLA: {request.lla}"
    )
    
    try:
        # Call repository function
        result = await update_sensor_last_seen(
            hostname=request.hostname,
            mac_address=request.mac_address,
            lla=request.lla
        )
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[UPDATE_SENSOR_ENDPOINT] Operation completed | "
            f"Status: {result['status']} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        # Return appropriate HTTP status based on result
        if not result.get("success", False):
            raise HTTPException(status_code=404, detail=result.get("message", "Update failed"))
        
        return result
    
    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e) if str(e) else "No error message available"
        
        error_msg = (
            f"Error processing request: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[UPDATE_SENSOR_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_str} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.post("/FS/sensor/update-metadata", tags=["sensors"])
async def update_sensor_metadata_endpoint(
    request: SensorMetadataUpdateRequest = Body(
        ...,
        description=(
            "Single or Batch metadata update. New clients, including Reggie, "
            "should use 'owner'. The legacy 'hostname' key remains accepted as "
            "a backward-compatible alias, and 'owner' takes precedence when "
            "both are supplied. There is no V2 metadata write endpoint."
        ),
        openapi_examples={
            "single_owner": {
                "summary": "Single metadata update using owner",
                "description": (
                    "Preferred format for new clients. Fields inside 'updates' "
                    "use lowercase/canonical Firestore metadata names. When "
                    "coordinates are supplied, provide x, y, and z."
                ),
                "value": {
                    "owner": "owner-1",
                    "mac_address": "mac-1",
                    "lla": "sensor-1",
                    "updates": {
                        "location": "Plot A",
                        "coordinates": {
                            "x": 1.0,
                            "y": 2.0,
                            "z": 3.0,
                        },
                    },
                },
            },
            "batch_owner": {
                "summary": "Batch metadata update using owner",
                "description": (
                    "Preferred Batch format for new clients. Each sensor item "
                    "may use 'owner' or the backward-compatible 'hostname' "
                    "alias; 'owner' wins when both are supplied."
                ),
                "value": {
                    "sensors": [
                        {
                            "owner": "owner-1",
                            "mac_address": "mac-1",
                            "lla": "sensor-1",
                            "updates": {
                                "location": "Plot A",
                            },
                        }
                    ]
                },
            },
        },
    ),
):
    """
    Update sensor metadata in Firestore with flexible field updates.

    This is the shared metadata write endpoint; there is no V2 write endpoint.
    This endpoint supports both single and batch updates:
    - Single: provide owner, mac_address, lla, and updates.
    - Batch: provide a sensors array; each item contains owner, mac_address,
      lla, and updates.

    New clients, including Reggie, should use owner. The legacy hostname key
    remains accepted as a backward-compatible alias in both modes. If both
    owner and hostname are supplied, owner takes precedence.

    Fields inside updates use lowercase/canonical Firestore metadata names.
    When coordinates are supplied, clients should provide x, y, and z.
    Coordinate, unknown-field, and all other write semantics are unchanged.

    Args:
        request: SensorMetadataUpdateRequest with either:
            - Single format: owner, mac_address, lla, updates
            - Batch format: sensors array

    Returns:
        dict: Operation result:
            - success (bool): True if operation succeeded
            - status (str): "updated" or "error"
            - message (str): Human-readable message
            - updated_fields (list): List of fields that were updated (single mode)
            - updated_llas (list): List of successfully updated LLAs (batch mode)
            - failed_llas (dict or list): Generic failure details, or missing
              submitted LLAs in a structured LLA_MISMATCH response
    """
    operation_start = time.time()
    
    try:
        # Auto-detect format: batch if "sensors" array is provided, otherwise single
        if request.sensors is not None:
            # Batch mode
            logger.info(f"[ENDPOINT] POST /FS/sensor/update-metadata | Batch mode | Sensors: {len(request.sensors)}")
            logger.info(
                f"[UPDATE_SENSOR_METADATA_ENDPOINT] Batch request received | "
                f"Sensors: {len(request.sensors)}"
            )
            
            # Call batch repository function
            result = await batch_update_sensor_metadata(request.sensors)
            
            total_duration = time.time() - operation_start
            logger.info(
                f"[UPDATE_SENSOR_METADATA_ENDPOINT] Batch operation completed | "
                f"Status: {result['status']} | "
                f"Updated: {len(result.get('updated_llas', []))} | "
                f"Failed: {len(result.get('failed_llas', {}) or {})} | "
                f"Duration: {total_duration:.3f}s"
            )
            
            # Return appropriate HTTP status based on result
            if not result.get("success", False):
                if result.get("error") == "LLA_MISMATCH":
                    return JSONResponse(status_code=400, content=result)
                raise HTTPException(status_code=400, detail=result.get("message", "Batch update failed"))
            
            return result
        
        else:
            # Single sensor mode (backward compatible)
            if not request.lla or not request.updates:
                raise HTTPException(
                    status_code=400,
                    detail="For single sensor update, 'lla' and 'updates' are required. For batch update, use 'sensors' array."
                )
            
            # Get owner from request (prefer owner over hostname for backward compatibility)
            owner = request.owner or request.hostname or ""
            
            logger.info(f"[ENDPOINT] POST /FS/sensor/update-metadata | Single mode | Owner: {owner} | MAC: {request.mac_address} | LLA: {request.lla} | Updates: {list(request.updates.keys())}")
            
            logger.info(
                f"[UPDATE_SENSOR_METADATA_ENDPOINT] Single request received | "
                f"Owner: {owner} | "
                f"MAC: {request.mac_address} | "
                f"LLA: {request.lla} | "
                f"Updates: {list(request.updates.keys())}"
            )
    
            # Call single repository function (repository still uses hostname parameter name)
            result = await update_sensor_metadata(
                hostname=owner,
                mac_address=request.mac_address or "",
                lla=request.lla,
                updates=request.updates
            )
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[UPDATE_SENSOR_METADATA_ENDPOINT] Operation completed | "
            f"Status: {result['status']} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        # Return appropriate HTTP status based on result
        if not result.get("success", False):
            if result.get("error") == "LLA_MISMATCH":
                return JSONResponse(status_code=400, content=result)
            raise HTTPException(status_code=400, detail=result.get("message", "Update failed"))
        
        return result
    
    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e) if str(e) else "No error message available"
        
        error_msg = (
            f"Error processing request: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[UPDATE_SENSOR_METADATA_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_str} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.post("/FS/sensor/delete", tags=["sensors"])
async def delete_sensor_endpoint(request: SensorUpdateRequest):
    """
    Hard-delete an existing sensor document from Firestore.

    Behavior:
    - If document MISSING: Return error (sensor not found)
    - If document EXISTS: Validate owner/mac match and delete

    Args:
        request: SensorUpdateRequest with hostname, mac_address, and lla
    """
    logger.info(f"[ENDPOINT] POST /FS/sensor/delete | Hostname: {request.hostname} | MAC: {request.mac_address} | LLA: {request.lla}")
    operation_start = time.time()
    logger.info(
        f"[DELETE_SENSOR_ENDPOINT] Request received | "
        f"Hostname: {request.hostname} | "
        f"MAC: {request.mac_address} | "
        f"LLA: {request.lla}"
    )

    try:
        result = await delete_sensor(
            hostname=request.hostname,
            mac_address=request.mac_address,
            lla=request.lla
        )

        total_duration = time.time() - operation_start
        logger.info(
            f"[DELETE_SENSOR_ENDPOINT] Operation completed | "
            f"Status: {result['status']} | "
            f"Duration: {total_duration:.3f}s"
        )

        if not result.get("success", False):
            status = result.get("status")
            if status == "not_found":
                raise HTTPException(status_code=404, detail=result.get("message", "Sensor not found"))
            if status == "mismatch":
                raise HTTPException(status_code=400, detail=result.get("message", "Owner/MAC mismatch"))
            raise HTTPException(status_code=500, detail=result.get("message", "Delete failed"))

        return result

    except HTTPException:
        raise
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e) if str(e) else "No error message available"

        error_msg = (
            f"Error processing request: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[DELETE_SENSOR_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_str} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get(
    "/GCP-FS/metadata/sensors",
    tags=["metadata"],
    summary="Get Sensor Metadata — Legacy Format",
    description=(
        "Returns sensor metadata in the existing legacy PascalCase and flattened contract. "
        "Retained for Raspberry Pi and existing legacy-client compatibility. "
        "New Reggie development should use `GET /GCP-FS/v2/metadata/sensors`. "
        "This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required), "
        "`exp_name` (optional exact-match filter).\n\n"
        "**Example request:** "
        "`/GCP-FS/metadata/sensors?owner=owner-1&mac_address=mac-1`"
    ),
    responses={
        200: {
            "description": "Successful legacy-format response",
            "content": {
                "application/json": {
                    "example": LEGACY_SENSOR_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)
async def get_all_sensors_metadata_endpoint(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
):
    """
    Get all sensors metadata from Firestore filtered by owner and mac_address.
    
    Query Parameters:
        owner (required): Owner identifier (e.g., "f4d_test")
        mac_address (required): MAC address (e.g., "aaaaaaaaaaaa")
        exp_name (optional): Filter by exact experiment name match
    
    Returns:
        dict: Query results with metadata in JSON format:
            - success (bool): True if successful
            - project (str): GCP project ID
            - dataset (str): owner (for compatibility)
            - table (str): {mac_address}_metadata (for compatibility)
            - full_table (str): Full table identifier (for compatibility)
            - count (int): Number of records found
            - data (list): List of metadata records
    
    Raises:
        HTTPException 500: If Firestore error occurs
    
    Example:
        GET /GCP-FS/metadata/sensors?owner=f4d_test&mac_address=aaaaaaaaaaaa
        GET /GCP-FS/metadata/sensors?owner=f4d_test&mac_address=aaaaaaaaaaaa&exp_name=Image_V2
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/metadata/sensors | Owner: {owner} | MAC: {mac_address} | Exp_Name: {exp_name or 'None'}")
    operation_start = time.time()
    logger.info(
        f"[GET_ALL_SENSORS_METADATA_ENDPOINT] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"Exp_Name: {exp_name or 'None'}"
    )
    
    try:
        # Get metadata from Firestore
        result = await get_all_sensors_metadata(owner, mac_address, exp_name)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_ALL_SENSORS_METADATA_ENDPOINT] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )
        
        return result
    
    except Exception as e:
        # Get more detailed error information
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"
        
        error_msg = (
            f"Error querying sensors metadata: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_ALL_SENSORS_METADATA_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get(
    "/GCP-FS/v2/metadata/sensors",
    tags=["metadata-v2"],
    summary="Get Sensor Metadata — Firestore Format",
    description=(
        "Returns sensor documents using their stored Firestore field names and nesting. "
        "Preserves stored lowercase fields, nested objects, null values, numeric zero, "
        "false, and empty values. Does not clean, rename, or remove legacy fields already "
        "stored in Firestore. Intended for Reggie and new clients. "
        "This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required), "
        "`exp_name` (optional exact-match filter).\n\n"
        "**Example request:** "
        "`/GCP-FS/v2/metadata/sensors?owner=owner-1&mac_address=mac-1`"
    ),
    responses={
        200: {
            "description": "Successful Firestore-format response",
            "content": {
                "application/json": {
                    "example": FIRESTORE_SENSOR_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)
async def get_all_sensors_metadata_v2_endpoint(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
):
    """
    Get sensors while preserving their canonical Firestore structure.

    Query parameters, filtering, status handling, and the outer response
    wrapper match the legacy sensors metadata endpoint.
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/v2/metadata/sensors | Owner: {owner} | MAC: {mac_address} | Exp_Name: {exp_name or 'None'}")
    operation_start = time.time()
    logger.info(
        f"[GET_ALL_SENSORS_METADATA_V2_ENDPOINT] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"Exp_Name: {exp_name or 'None'}"
    )

    try:
        result = await get_all_sensors_metadata_canonical(owner, mac_address, exp_name)

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_ALL_SENSORS_METADATA_V2_ENDPOINT] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )

        return result

    except Exception as e:
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"

        error_msg = (
            f"Error querying sensors metadata: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_ALL_SENSORS_METADATA_V2_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


router.add_api_route(
    "/GCP-FS/metadata/active",
    query_active_metadata,
    methods=["GET"],
    tags=["metadata"],
    summary="Get Sensor Metadata by LLA — Legacy Format",
    description=(
        "Returns one matching sensor using the legacy PascalCase and flattened contract. "
        "Retained for backward compatibility. This endpoint is read-only.\n\n"
        "**Query parameters:** `mac_address` (required), `lla` (required), and either "
        "`owner` or `hostname`. When both are supplied, `owner` takes precedence.\n\n"
        "**Example request:** "
        "`/GCP-FS/metadata/active?owner=owner-1&mac_address=mac-1&lla=sensor-1`"
    ),
    responses={
        200: {
            "description": "Successful legacy-format response",
            "content": {
                "application/json": {
                    "example": LEGACY_SENSOR_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)

router.add_api_route(
    "/GCP-FS/v2/metadata/active",
    query_active_metadata_v2,
    methods=["GET"],
    tags=["metadata-v2"],
    summary="Get Sensor Metadata by LLA — Firestore Format",
    description=(
        "Returns one matching sensor using its stored Firestore structure. "
        "Preserves nested objects and null values. Does not clean polluted stored fields. "
        "Intended for Reggie and new clients. This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required), "
        "`lla` (required). Unlike the legacy endpoint, the `hostname` alias is not "
        "accepted here.\n\n"
        "**Example request:** "
        "`/GCP-FS/v2/metadata/active?owner=owner-1&mac_address=mac-1&lla=sensor-1`"
    ),
    responses={
        200: {
            "description": "Successful Firestore-format response",
            "content": {
                "application/json": {
                    "example": FIRESTORE_SENSOR_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)


@router.get(
    "/GCP-FS/last-package",
    tags=["metadata"],
    summary="Get Sensor Metadata with Last Package — Legacy Format",
    description=(
        "Returns sensor metadata in the legacy contract, including each sensor's "
        "Last_Package payload. Retained for existing clients. This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required), "
        "`exp_name` (optional exact-match filter).\n\n"
        "**Example request:** "
        "`/GCP-FS/last-package?owner=owner-1&mac_address=mac-1`"
    ),
    responses={
        200: {
            "description": "Successful legacy-format response",
            "content": {
                "application/json": {
                    "example": LAST_PACKAGE_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)
async def get_last_package_endpoint(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
):
    """
    Get sensor metadata and Last_Package from Firestore filtered by owner and mac_address.

    Query Parameters:
        owner (required): Owner identifier (e.g., "f4d_test")
        mac_address (required): MAC address (e.g., "aaaaaaaaaaaa")
        exp_name (optional): Filter by exact experiment name match

    Returns:
        dict: Same shape as /GCP-FS/metadata/sensors; each item in data includes Last_Package.

    Example:
        GET /GCP-FS/last-package?owner=f4d_test&mac_address=aaaaaaaaaaaa
        GET /GCP-FS/last-package?owner=f4d_test&mac_address=aaaaaaaaaaaa&exp_name=Image_V2
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/last-package | Owner: {owner} | MAC: {mac_address} | Exp_Name: {exp_name or 'None'}")
    operation_start = time.time()
    logger.info(
        f"[GET_LAST_PACKAGE_ENDPOINT] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"Exp_Name: {exp_name or 'None'}"
    )

    try:
        result = await get_last_package_metadata(owner, mac_address, exp_name)

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_LAST_PACKAGE_ENDPOINT] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )

        return result

    except Exception as e:
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"

        error_msg = (
            f"Error querying last-package metadata: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_LAST_PACKAGE_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get(
    "/GCP-FS/v2/last-package",
    tags=["metadata-v2"],
    summary="Get Sensor Metadata with Last Package — Firestore Format",
    description=(
        "Returns sensor documents using their stored Firestore field names and nesting, "
        "including each sensor's last_package payload. Preserves stored lowercase fields, "
        "nested objects, null values, numeric zero, false, and empty values. Intended for "
        "Reggie and new clients. This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required), "
        "`exp_name` (optional exact-match filter).\n\n"
        "**Example request:** "
        "`/GCP-FS/v2/last-package?owner=owner-1&mac_address=mac-1`"
    ),
    responses={
        200: {
            "description": "Successful Firestore-format response",
            "content": {
                "application/json": {
                    "example": LAST_PACKAGE_V2_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)
async def get_last_package_v2_endpoint(
    owner: str,
    mac_address: str,
    exp_name: Optional[str] = None
):
    """
    Get sensors while preserving their canonical Firestore structure, including
    each sensor's last_package payload.

    Query parameters, filtering, and the outer response wrapper mirror the
    legacy last-package endpoint; only per-document serialization differs.

    Example:
        GET /GCP-FS/v2/last-package?owner=f4d_test&mac_address=aaaaaaaaaaaa
        GET /GCP-FS/v2/last-package?owner=f4d_test&mac_address=aaaaaaaaaaaa&exp_name=Image_V2
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/v2/last-package | Owner: {owner} | MAC: {mac_address} | Exp_Name: {exp_name or 'None'}")
    operation_start = time.time()
    logger.info(
        f"[GET_LAST_PACKAGE_V2_ENDPOINT] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address} | "
        f"Exp_Name: {exp_name or 'None'}"
    )

    try:
        result = await get_last_package_metadata_canonical(owner, mac_address, exp_name)

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_LAST_PACKAGE_V2_ENDPOINT] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )

        return result

    except Exception as e:
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"

        error_msg = (
            f"Error querying last-package metadata: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_LAST_PACKAGE_V2_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get(
    "/GCP-FS/metadata/experiments",
    tags=["metadata"],
    summary="Get Experiment Metadata Summaries",
    description=(
        "Returns experiment names and aggregate sensor statistics from Firestore for the "
        "requested owner and MAC address. This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required).\n\n"
        "**Example request:** "
        "`/GCP-FS/metadata/experiments?owner=owner-1&mac_address=mac-1`"
    ),
    responses={
        200: {
            "description": "Successful experiment-summary response",
            "content": {
                "application/json": {
                    "example": EXPERIMENT_SUMMARIES_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)
async def get_experiment_names_endpoint(
    owner: str,
    mac_address: str
):
    """
    Get all experiment names with statistics from Firestore filtered by owner and mac_address.
    
    Query Parameters:
        owner (required): Owner identifier (e.g., "f4d_test")
        mac_address (required): MAC address (e.g., "aaaaaaaaaaaa")
    
    Returns:
        dict: Query results with experiment statistics:
            - success (bool): True if successful
            - project (str): GCP project ID
            - dataset (str): owner (for compatibility)
            - table (str): {mac_address}_metadata (for compatibility)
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
    
    Raises:
        HTTPException 500: If Firestore error occurs
    
    Example:
        GET /GCP-FS/metadata/experiments?owner=f4d_test&mac_address=aaaaaaaaaaaa
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/metadata/experiments | Owner: {owner} | MAC: {mac_address}")
    operation_start = time.time()
    logger.info(
        f"[GET_EXPERIMENT_NAMES_ENDPOINT] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address}"
    )
    
    try:
        # Get experiment names from Firestore
        result = await get_experiment_names(owner, mac_address)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_EXPERIMENT_NAMES_ENDPOINT] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )
        
        return result
    
    except Exception as e:
        # Get more detailed error information
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"
        
        error_msg = (
            f"Error querying experiment names: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_EXPERIMENT_NAMES_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get(
    "/GCP-FS/v2/metadata/experiments",
    tags=["metadata-v2"],
    summary="Get Experiment Metadata Summaries — Firestore Format",
    description=(
        "Returns experiment names and aggregate sensor statistics from Firestore for the "
        "requested owner and MAC address. Uses the same lowercase aggregate contract as "
        "the legacy endpoint; this is an aggregate/derived response, not a raw sensor "
        "document, so no field transformation is needed for V2. Intended for Reggie and "
        "new clients. This endpoint is read-only.\n\n"
        "**Query parameters:** `owner` (required), `mac_address` (required).\n\n"
        "**Example request:** "
        "`/GCP-FS/v2/metadata/experiments?owner=owner-1&mac_address=mac-1`"
    ),
    responses={
        200: {
            "description": "Successful experiment-summary response",
            "content": {
                "application/json": {
                    "example": EXPERIMENT_SUMMARIES_RESPONSE_EXAMPLE,
                }
            },
        }
    },
)
async def get_experiment_names_v2_endpoint(
    owner: str,
    mac_address: str
):
    """
    Get all experiment names with statistics from Firestore filtered by owner and mac_address.

    Identical aggregation and response contract as the legacy experiments endpoint;
    kept as a separate route entry point (calling get_experiment_names_canonical())
    so future legacy-only changes cannot affect V2 without an explicit review.

    Example:
        GET /GCP-FS/v2/metadata/experiments?owner=f4d_test&mac_address=aaaaaaaaaaaa
    """
    logger.info(f"[ENDPOINT] GET /GCP-FS/v2/metadata/experiments | Owner: {owner} | MAC: {mac_address}")
    operation_start = time.time()
    logger.info(
        f"[GET_EXPERIMENT_NAMES_V2_ENDPOINT] Starting query | "
        f"Owner: {owner} | "
        f"MAC: {mac_address}"
    )

    try:
        result = await get_experiment_names_canonical(owner, mac_address)

        total_duration = time.time() - operation_start
        logger.info(
            f"[GET_EXPERIMENT_NAMES_V2_ENDPOINT] Query completed | "
            f"Count: {result['count']} | "
            f"Total duration: {total_duration:.3f}s"
        )

        return result

    except Exception as e:
        error_type = type(e).__name__
        error_repr = repr(e)
        error_str = str(e) if str(e) else "No error message available"

        error_msg = (
            f"Error querying experiment names: {error_str} "
            f"(Type: {error_type})"
        )
        total_duration = time.time() - operation_start
        logger.error(
            f"[GET_EXPERIMENT_NAMES_V2_ENDPOINT] Unexpected error | "
            f"Type: {error_type} | "
            f"Error: {error_repr} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)


@router.get("/GCP-FS/permissions/resolve", response_model=PermissionsResolveResponse, tags=["permissions"])
async def resolve_permissions_endpoint(email: str = Query(..., description="User's email address")):
    """
    Resolve all owner and MAC address combinations from user email.
    
    Query Parameters:
        email (required): User's email address
        
    Returns:
        PermissionsResolveResponse: Response with owners array, each containing owner, mac_addresses,
        and devices (per-MAC enrichment from BigQuery F4D_mac_to_device).
        
    Raises:
        HTTPException 404: If no permissions found for the email
        HTTPException 500: If response format is invalid
        HTTPException 502/503: If BigQuery service is unavailable
    """
    logger.info(f"[ENDPOINT] GET permissions/resolve | Email: {email}")
    operation_start = time.time()
    
    try:
        result = await resolve_permissions_by_email(email)
        
        total_duration = time.time() - operation_start
        logger.info(
            f"[RESOLVE_PERMISSIONS] Successfully resolved | "
            f"Email: {email} | "
            f"Owners: {len(result['owners'])} | "
            f"Total MACs: {sum(len(owner['mac_addresses']) for owner in result['owners'])} | "
            f"Duration: {total_duration:.3f}s"
        )
        
        return PermissionsResolveResponse(
            success=True,
            email=result["email"],
            owners=result["owners"]
        )
        
    except PermissionsNotFoundError:
        total_duration = time.time() - operation_start
        logger.warning(
            f"[RESOLVE_PERMISSIONS] No permissions found | "
            f"Email: {email} | "
            f"Duration: {total_duration:.3f}s"
        )
        raise HTTPException(
            status_code=404,
            detail="No permissions found for this email"
        )
    except PermissionsResponseFormatError as e:
        total_duration = time.time() - operation_start
        logger.error(
            f"[RESOLVE_PERMISSIONS] Invalid response format | "
            f"Email: {email} | "
            f"Error: {str(e)} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=str(e))
    except PermissionsServiceError as e:
        total_duration = time.time() - operation_start
        status_code = e.status_code or 500
        
        # Map status codes appropriately
        if status_code in [502, 503]:
            error_msg = "Upstream permissions service unavailable"
        else:
            error_msg = str(e) if str(e) else "Permissions service error"
        
        logger.error(
            f"[RESOLVE_PERMISSIONS] Service error | "
            f"Email: {email} | "
            f"Status: {status_code} | "
            f"Error: {error_msg} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=status_code, detail=error_msg)
    except Exception as e:
        total_duration = time.time() - operation_start
        error_type = type(e).__name__
        error_str = str(e) if str(e) else "No error message available"
        error_msg = (
            f"Unexpected error resolving permissions: {error_str} "
            f"(Type: {error_type})"
        )
        logger.error(
            f"[RESOLVE_PERMISSIONS] Unexpected error | "
            f"Email: {email} | "
            f"Type: {error_type} | "
            f"Error: {error_str} | "
            f"Duration: {total_duration:.3f}s",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail=error_msg)
