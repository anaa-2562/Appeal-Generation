from azure.storage.blob import ContainerClient
import os


def download_files_from_container(claim_id):

    base_url = "https://sthxprodeu01.blob.core.windows.net/appealfiling"
    sas_token = (
        "sp=racwdl&st=2025-10-27T07:13:34Z&se=2025-12-31T15:28:34Z&spr=https&sv=2024-11-04&sr=c&sig=76cmqbS8huThT5WJD%2FSc2JR%2BoPWA%2FLCZIfqzgBU8n7o%3D"
    )
    container_url = f"{base_url}?{sas_token.lstrip('?')}"
    print(container_url, "container_url")

    # Use ContainerClient with a container SAS URL
    container_client = ContainerClient.from_container_url(container_url)

    local_folder = os.path.join("appeals", claim_id)
    os.makedirs(local_folder, exist_ok=True)

    # Ensure we only fetch blobs in this claim prefix
    prefix = f"{claim_id}/" if not claim_id.endswith("/") else claim_id

    for blob in container_client.list_blobs():
        if 'claim_id' in blob.name:
            print(blob.name,'blob.name')
            blob_name = blob.name.split("/")[-1]  # Only file name
            local_path = os.path.join(local_folder, blob_name)

            print(f"Downloading: {blob.name}")

            blob_client = container_client.get_blob_client(blob.name)
            with open(local_path, "wb") as f:
                f.write(blob_client.download_blob().readall())

            print(f"Saved: {local_path}")
            # if output_date_string in blob.name:
        #     if 'results'==i:
        #         process_name ='DynamicPainMaster'

        #         local_file_name = f"{local_directory}\PRD_DynamicPainMaster_{output_date_string}.csv"

        #     elif 'results-audentes-cpi'==i and 'Red' in blob.name or 'red' in blob.name:
        #         process_name='AudentesFollowupSheet'

        #         local_file_name = f"{local_directory}\PRD_CPIMaster_{output_date_string}.csv"
        #     elif 'results-audentes-cssa'==i:
        #         process_name = 'CPIMaster'
        #         local_file_name = f"{local_directory}\PRD_AudentesFollowupSheet_{output_date_string}.csv"


        #     elif 'results-audentes-cpi'==i and 'Yellow' in blob.name or 'yellow' in blob.name:
        #         continue
        #     blob_client = container_client.get_blob_client(blob.name)
        #     # local_file_name = f"{local_directory}\{blob.name}"  # Construct the local file path
        #     with open(local_file_name, "wb") as local_file:
        #         # try:
        #         try:
        #             blob_data = blob_client.download_blob()

        #             local_file.write(blob_data.readall())
        #             update_log('File_download_status',uuid_id,'Yes')

        #         except:
        #             update_log('File_download_status', uuid_id, 'No')

        #         if 'DynamicPainMaster'==process_name:
        #             email_sendig('Hi Team',
        #                             'Ar Allocation model has successfully ran,please find attached result file',
        #                             'Ar Allocation Model', local_file_name)

        #             update_log('Result_File_sent_on_mail_status', uuid_id, 'Yes')

        #         # email_sendig("hxautomation@jindalx.com","Team",local_file_name,"please find below attachement",f"{name_files[k]}-{input_date}")
        #         print(f"Downloaded: {blob.name} to {local_file_name}")

if __name__ == "__main__":
    download_files_from_container('2381787')