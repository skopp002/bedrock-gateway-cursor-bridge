# Icon provenance

AWS icons: AWS Architecture Icons package (`Icon-package_04302026`), rasterised with
`rsvg-convert -h 384 -a`.

| File | Source SVG |
| --- | --- |
| `elb.png` | Architecture-Service-Icons/Arch_Networking-Content-Delivery/64/Arch_Elastic-Load-Balancing_64.svg |
| `fargate.png` | Architecture-Service-Icons/Arch_Containers/64/Arch_AWS-Fargate_64.svg |
| `dynamodb.png` | Architecture-Service-Icons/Arch_Databases/64/Arch_Amazon-DynamoDB_64.svg |
| `secrets-manager.png` | Architecture-Service-Icons/Arch_Security-Identity/64/Arch_AWS-Secrets-Manager_64.svg |
| `bedrock.png` | Architecture-Service-Icons/Arch_Artificial-Intelligence/64/Arch_Amazon-Bedrock_64.svg |
| `iam-role.png` | Resource-Icons/Res_Security-Identity/Res_AWS-Identity-Access-Management_Role_48.svg |
| `user.png` | Resource-Icons/Res_General-Icons/Res_48_Light/Res_User_48_Light.svg |
| `client.png` | Resource-Icons/Res_General-Icons/Res_48_Light/Res_Client_48_Light.svg |
| `s3.png` | Architecture-Service-Icons/Arch_Storage/64/Arch_Amazon-Simple-Storage-Service_64.svg |
| `cloudtrail.png` | Architecture-Service-Icons/Arch_Management-Tools/64/Arch_AWS-CloudTrail_64.svg |
| `cloudwatch.png` | Architecture-Service-Icons/Arch_Management-Tools/64/Arch_Amazon-CloudWatch_64.svg |
| `vpc-endpoint.png` | Resource-Icons/Res_Networking-Content-Delivery/Res_Amazon-VPC_Endpoints_48.svg |

Choices:
- Bedrock Gateway is a feature of Amazon Bedrock and has no icon of its own, so it uses the
  Bedrock service icon. Its caption and the "Amazon Bedrock" zone tell it apart from the
  models tile.
- Okta and Cursor have no logo files in the repo, so they are drawn as text glyph tiles
  rather than borrowing an approximate icon.
- The bedrock-runtime interface endpoint uses the VPC *Endpoints* resource icon rather than
  the PrivateLink service icon: the tile is one endpoint in the customer's VPC, not the service.
