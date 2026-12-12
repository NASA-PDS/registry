===========
Delete Data
===========

Before You Begin
****************

- Access to the Registry Service configured per :doc:`/connection-setup`
- Registry Manager installed per :doc:`/install/install`


Run the Delete Command
**********************

Run Registry Manager's ``delete-data`` command. Replace ``{venue}``, ``{node}``, and the
identifier with your values.

**Linux / macOS — delete by LIDVID:**

.. code-block:: bash

   registry-manager delete-data \
       -auth $HOME/.pds/registry-auth-{venue}.txt \
       -es file://$HOME/.pds/registry-config-{node}-{venue}.xml \
       -lidvid urn:nasa:pds:context:target:asteroid.4_vesta::1.1

**Linux / macOS — delete by LID:**

.. code-block:: bash

   registry-manager delete-data \
       -auth $HOME/.pds/registry-auth-{venue}.txt \
       -es file://$HOME/.pds/registry-config-{node}-{venue}.xml \
       -lid urn:nasa:pds:context:target:asteroid.4_vesta

**Linux / macOS — delete by package / job ID:**

.. code-block:: bash

   registry-manager delete-data \
       -auth $HOME/.pds/registry-auth-{venue}.txt \
       -es file://$HOME/.pds/registry-config-{node}-{venue}.xml \
       -packageId 8d12a9ba-2ba0-4d80-8ce9-65da271ecf89

**Linux / macOS — delete all data:**

.. code-block:: bash

   registry-manager delete-data -all \
       -auth $HOME/.pds/registry-auth-{venue}.txt \
       -es file://$HOME/.pds/registry-config-{node}-{venue}.xml

**Windows — delete by LIDVID:**

.. code-block:: powershell

   .\registry-manager.bat delete-data `
       -auth '%USERPROFILE%\.pds\registry-auth-{venue}.txt' `
       -es 'file:///%USERPROFILE%\.pds\registry-config-{node}-{venue}.xml' `
       -lidvid 'urn:nasa:pds:insight_rad:data_derived::7.0'

**Windows — delete by package / job ID:**

.. code-block:: powershell

   .\registry-manager.bat delete-data `
       -auth '%USERPROFILE%\.pds\registry-auth-{venue}.txt' `
       -es 'file:///%USERPROFILE%\.pds\registry-config-{node}-{venue}.xml' `
       -packageId 8d12a9ba-2ba0-4d80-8ce9-65da271ecf89


Choose a Delete Option
**********************

``delete-data`` can select documents by LIDVID, collection, or package ID. The options differ
a great deal in speed and in how much they remove.

.. list-table::
   :header-rows: 1
   :widths: 20 40 40

   * - Option
     - What it deletes
     - Speed
   * - ``-lidvid``
     - The documents with that LIDVID, in the registry index. Also deletes the refs entries
       whose collection is that LIDVID.
     - One request per LIDVID. Fast for a few LIDVIDs, slow for many.
   * - ``-collection``
     - The collection's primary member products, then the collection and its refs entries.
       Secondary references are not deleted.
     - One request per member product. Slow for large collections.
   * - ``-packageId``
     - Every document in the registry and refs indices with that package ID.
     - Two requests in total (one per index). Fast, even for tens of thousands of documents.

A package ID identifies a harvest run, not a bundle. One run can load several bundles, so a
package can hold documents that belong to other bundles. ``-packageId`` deletes all of them.

Check a Package Before Deleting by Package ID
=============================================

Count what a package holds before using ``-packageId``. The following search groups the
documents in the package by whether their LIDVID starts with the prefix you intend to delete.
Run it against the registry index, then again against the refs index with
``collection_lidvid`` in place of ``lidvid``.

.. code-block:: json

   {
     "size": 0,
     "query": { "terms": { "_package_id": ["<package-id>"] } },
     "aggs": {
       "by_package": {
         "terms": { "field": "_package_id" },
         "aggs": {
           "matching_prefix": {
             "filter": { "wildcard": { "lidvid": "<lidvid-prefix>*" } }
           },
           "other": {
             "filter": {
               "bool": { "must_not": { "wildcard": { "lidvid": "<lidvid-prefix>*" } } }
             },
             "aggs": {
               "sample": { "top_hits": { "size": 5, "_source": ["lidvid"] } }
             }
           }
         }
       }
     }
   }

If ``other`` is 0 for a package in both indices, the package holds only the data you are
deleting and ``-packageId`` is safe. If it is not 0, do not use ``-packageId`` for that
package. Delete its matching documents with ``-lidvid`` or ``-collection`` instead.

Delete by package ID, using shell variables:

.. code-block:: bash

   AUTH_FILE="$HOME/.pds/registry-auth-<venue>.txt"
   REGISTRY_URL="file://$HOME/.pds/registry-config-<node>-<venue>.xml"
   PACKAGE_ID="<package-id>"

   registry-manager delete-data \
       -auth "${AUTH_FILE}" \
       -registry "${REGISTRY_URL}" \
       -packageId "${PACKAGE_ID}"
