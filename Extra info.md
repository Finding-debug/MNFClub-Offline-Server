@everyone Server source code published here : https://gitlab.com/MNFAnonClub/mnfprivateclub

I will leave you to it, I do not have time to maintain and run this server on my own. FYI the server was hosted in a AWS Lambda instance for free.

If an swf file is missing, you can simply run a wget command such as "wget http://212.8.253.114/swf2/sex_poledance_2.swf " to retrieve the original one from the official server. You can then edit the file in JPEXS or even create a new animation and use it in a sex scene.

The extract_cum_acts.py file is used to populate the cum acts database for sexbots to be able to cum on the desired spot.
The patch.py file looks for the official IP in the executable and patches is with your server IP. Beware that the patched IP should have the same size as the original IP not to corrupt the file. Eg, the official IP is 13 bytes long 212.8.253.114. Imagine that you want to patch with 10.10.10.10, you will need to add zeros to make it match the length : 10.10.10.0010.

Otherwise, the code is very readable so you'll manage. Note that this server has been built by proxying the client/server communications so if a feature is missing you can check how it operates on the official server then replicate the behavior on your private server. I think what I've shared is a very great base for your own private server.
